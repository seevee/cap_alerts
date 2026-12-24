"""Sensor entities for CAP Alerts: count, last updated, and per-alert entities."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from collections.abc import Set as AbstractSet
from datetime import UTC, datetime
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import slugify

from .const import CONF_PROVIDER, DOMAIN, INCIDENT_DEVICE_CLASS, PLATFORM_VERSION
from .coordinator import AlertsDataUpdateCoordinator
from .model import CAPAlert
from .normalize import count_by_onset
from .payload import UNRECORDED_ATTRIBUTES, fit_to_budget

# Every entity on this platform reads from the coordinator's cached data and
# never polls upstream itself, so there is no request concurrency to cap.
PARALLEL_UPDATES = 0


def _short_hash(unique_id: str) -> str:
    """Return the 8-char SHA-1 prefix used to disambiguate entity IDs (RFC §2.2)."""
    return hashlib.sha1(unique_id.encode()).hexdigest()[:8]


def _alert_object_id(unique_id: str, event: str) -> str:
    """Build the collision-proof object_id for an alert entity."""
    return f"cap_alert_{slugify(event)}_{_short_hash(unique_id)}"


def _classify_sync(
    current_ids: set[str],
    tracked_ids: set[str],
    grace_ids: AbstractSet[str],
) -> tuple[set[str], set[str]]:
    """Compute (to_add, to_remove) sets for one coordinator cycle.

    `grace_ids` are tracked IDs hydrated from the registry that no fetch has
    settled yet; they are exempted from removal on this cycle.
    """
    to_add = current_ids - tracked_ids
    to_remove = (tracked_ids - current_ids) - grace_ids
    return to_add, to_remove


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up CAP Alerts sensor entities."""
    coordinator: AlertsDataUpdateCoordinator = entry.runtime_data

    # Static diagnostic sensors
    async_add_entities(
        [CountSensor(coordinator, entry), LastUpdatedSensor(coordinator, entry)]
    )

    ent_reg = er.async_get(hass)

    # A provider that holds every alert within a radius of the entry's
    # position says so with ``places_alerts`` (#316). ``CountSensor`` then
    # counts those at the position, and two more sensors count the rest and
    # the whole. They exist only while the provider places alerts: the option
    # that decides it reloads the entry, and the two are taken out of the
    # registry when it is turned off, where they would otherwise stay.
    placed_counts = (NearbyCountSensor, AreaCountSensor)
    if getattr(coordinator.provider, "places_alerts", False):
        async_add_entities([kind(coordinator, entry) for kind in placed_counts])
    else:
        for kind in placed_counts:
            stale = ent_reg.async_get_entity_id(
                "sensor", DOMAIN, f"{entry.entry_id}_{kind.unique_suffix}"
            )
            if stale is not None:
                ent_reg.async_remove(stale)

    # Dynamic alert entities
    tracked: dict[str, AlertEntity] = {}

    # Hydrate tracked set from entity registry on startup and re-add them
    # to the platform so they can write state. Without this, hydrated
    # entities block creation of new entities for the same alert ID but
    # never become platform-registered, leaving them unavailable.
    provider = entry.data[CONF_PROVIDER]
    alert_prefix = f"{entry.entry_id}_{provider}_"
    for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
        if not ent.unique_id.startswith(alert_prefix):
            continue
        alert_id = ent.unique_id.removeprefix(alert_prefix)
        tracked[alert_id] = AlertEntity(coordinator, entry, alert_id)
    if tracked:
        async_add_entities(list(tracked.values()))

    @callback
    def _sync_alert_entities() -> None:
        # No fetch has landed yet: at boot the platform loads before the first
        # one (#404), and "no data" says nothing about which alerts are gone.
        alerts_by_id = coordinator.data
        if alerts_by_id is None:
            return
        current_ids = set(alerts_by_id)
        tracked_ids = set(tracked)

        # Hydrated entities stay until the store settles them, which takes a
        # second fetch rather than a second update: a stream rebuild a minute
        # after boot can't recover what the seed backfill missed (#252).
        to_add, to_remove = _classify_sync(
            current_ids, tracked_ids, coordinator.boot_pending_ids
        )

        # Additions: batched single call
        if to_add:
            new_entities: list[AlertEntity] = []
            for alert_id in to_add:
                entity = AlertEntity(coordinator, entry, alert_id)
                tracked[alert_id] = entity
                new_entities.append(entity)
            async_add_entities(new_entities)

        # Removals wait while the coordinator holds events through startup:
        # a held ``incident_removed`` names this entity, and a device, area or
        # label trigger only matches it while it is still registered (#361).
        # The re-sync after the drain removes whatever is still gone by then.
        if to_remove and coordinator.holding_events:
            coordinator.async_after_held_events(_sync_alert_entities)
            return

        # Removals: idempotent — check the registry before calling async_remove
        for alert_id in to_remove:
            removed: AlertEntity | None = tracked.pop(alert_id, None)
            if removed is None:
                continue
            if ent_reg.async_get(removed.entity_id):
                ent_reg.async_remove(removed.entity_id)

    unsub = coordinator.async_add_listener(_sync_alert_entities)
    entry.async_on_unload(unsub)
    _sync_alert_entities()


class _CAPAlertsEntity(CoordinatorEntity[AlertsDataUpdateCoordinator], SensorEntity):
    """Base class for CAP Alerts entities."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AlertsDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator)
        self._entry = entry

    @property
    def device_info(self) -> DeviceInfo:
        return self.coordinator.device_info

    @property
    def available(self) -> bool:
        """Unavailable until the entry's first fetch lands (issue #404).

        At boot the platforms load before that fetch, and an entity reading no
        data would otherwise pass through ``unknown`` (or a count of 0) on the
        way to its real state, a change a state automation could act on.
        """
        return super().available and self.coordinator.data is not None


def _placement(
    coordinator: AlertsDataUpdateCoordinator,
) -> Mapping[str, float | None]:
    """How far each alert is from the entry's position, in km, by alert ID.

    A provider that places its alerts (#316) keeps this as ``placement``: 0
    for an alert that applies at the position, ``None`` for one it could not
    place. Empty for every other provider.
    """
    return getattr(coordinator.provider, "placement", None) or {}


def _held(coordinator: AlertsDataUpdateCoordinator) -> list[CAPAlert]:
    """Every alert the entry holds."""
    return list((coordinator.data or {}).values())


def _at_position(coordinator: AlertsDataUpdateCoordinator) -> list[CAPAlert]:
    """The alerts that apply at the position, or may.

    Every alert not known to be elsewhere, so all of them for a provider that
    does not place alerts. One that could not be placed is among them: were
    it counted as nearby, a count of zero here would say that nothing applies
    at the position when something may.
    """
    placement = _placement(coordinator)
    return [a for a in _held(coordinator) if not placement.get(a.id)]


def _nearby(coordinator: AlertsDataUpdateCoordinator) -> list[CAPAlert]:
    """The alerts within the radius that do not apply at the position."""
    placement = _placement(coordinator)
    return [a for a in _held(coordinator) if placement.get(a.id)]


def _breakdown(alerts: list[CAPAlert]) -> dict[str, int]:
    """How many of these alerts are in force now, and how many still to start."""
    active, upcoming = count_by_onset(alerts, datetime.now(UTC))
    return {"active": active, "upcoming": upcoming}


class CountSensor(_CAPAlertsEntity):
    """Sensor showing the number of active alerts.

    Where the provider holds every alert within a radius (#316), this is the
    number that apply at the position. That is what it has always counted, so
    an automation on it keeps its meaning when an entry starts to hold the
    alerts nearby as well.
    """

    # The unique ID after the entry's own.
    unique_suffix = "count"

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_translation_key = "alert_count"

    def __init__(
        self,
        coordinator: AlertsDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_{self.unique_suffix}"

    @property
    def native_value(self) -> int:
        return len(_at_position(self.coordinator))

    @property
    def extra_state_attributes(self) -> dict[str, int]:
        """Break the total down into alerts in force now vs. still to start.

        The state stays the total (issue #99): templates already key off it,
        so the breakdown rides along as attributes rather than changing what
        the number means. Recomputed on read against the wall clock, so an
        upcoming alert crosses over at the next poll rather than waiting for
        the feed to restate it.
        """
        return _breakdown(_at_position(self.coordinator))


class NearbyCountSensor(CountSensor):
    """The alerts within the radius that do not apply at the position (#316)."""

    _attr_translation_key = "nearby_alert_count"
    unique_suffix = "count_nearby"

    @property
    def native_value(self) -> int:
        return len(_nearby(self.coordinator))

    @property
    def extra_state_attributes(self) -> dict[str, int]:
        return _breakdown(_nearby(self.coordinator))


class AreaCountSensor(CountSensor):
    """Every alert within the radius, at the position or nearby (#316)."""

    _attr_translation_key = "area_alert_count"
    unique_suffix = "count_area"

    @property
    def native_value(self) -> int:
        return len(_held(self.coordinator))

    @property
    def extra_state_attributes(self) -> dict[str, int]:
        return _breakdown(_held(self.coordinator))


class LastUpdatedSensor(_CAPAlertsEntity, RestoreSensor):
    """When the alert set last changed: an alert issued, updated or ended.

    Not the last poll (issue #323). A poll that changes nothing is the absence
    of a cause to Home Assistant, and a timestamp that moved on every one
    wrote a recorder row and an Activity row per poll per entry, all saying
    so. The poll time is on the count sensor's ``last_reported``, which
    advances on an unchanged write (in templates and the recorder; the REST
    and websocket state keep the last real change's value, since core's
    cached state JSON is not refreshed by an unchanged write), and in
    diagnostics as ``last_success``; a failed poll makes the entry
    unavailable. Restored across a restart, or a quiet entry would
    read unknown until something happened.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP
    _attr_translation_key = "last_updated"

    def __init__(
        self,
        coordinator: AlertsDataUpdateCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_last_updated"

    async def async_added_to_hass(self) -> None:
        """Seed the coordinator from the saved state when it has none yet.

        The store starts empty at boot, so a change before the restart is only
        known here. A change the coordinator saw since boot is newer than
        anything saved, and keeps.
        """
        await super().async_added_to_hass()
        if self.coordinator.last_change_time is not None:
            return
        saved = await self.async_get_last_sensor_data()
        if saved is not None and isinstance(saved.native_value, datetime):
            self.coordinator.last_change_time = saved.native_value

    @property
    def native_value(self) -> datetime | None:
        return self.coordinator.last_change_time

    @callback
    def _handle_coordinator_update(self) -> None:
        """Write under the cycle's context, so Activity can name the cause (#310).

        This is the one entity whose changes Activity lists: the count sensor
        has a state class and an alert entity a device class logbook takes as
        numeric, so both are continuous to it and get no rows. Logbook names
        the first row it saw with a context as the cause of the rest, hidden
        rows included, and listeners run in no order Home Assistant promises
        (core 2026.4 wrote the count before this sensor), so a hidden write
        must not take the context either: it could be the origin this row is
        traced to. Set right before the write rather than when the cycle
        began, since Home Assistant honours a context set on an entity within
        the last 5 s and a slow fetch takes longer. The first write on being
        added takes none; logbook never shows it.
        """
        self.async_set_context(self.coordinator.cycle_context)
        super()._handle_coordinator_update()


class AlertEntity(_CAPAlertsEntity):
    """Sensor representing a single active weather alert."""

    # Not a ``SensorDeviceClass`` member: core sets custom classes aside before
    # it validates, which ``tests/test_device_class_binding.py`` pins (#277).
    _attr_device_class = INCIDENT_DEVICE_CLASS  # type: ignore[assignment]
    # Keeps what is unbounded or never settles out of history, and, because
    # the recorder measures its ceiling against the recorded set, out of the
    # attribute budget as well. All of it stays on the live state. Which
    # attributes, and why each, is beside the set.
    _unrecorded_attributes = UNRECORDED_ATTRIBUTES

    def __init__(
        self,
        coordinator: AlertsDataUpdateCoordinator,
        entry: ConfigEntry,
        alert_id: str,
    ) -> None:
        super().__init__(coordinator, entry)
        self._alert_id = alert_id
        provider = entry.data[CONF_PROVIDER]
        self._attr_unique_id = f"{entry.entry_id}_{provider}_{alert_id}"

    async def async_added_to_hass(self) -> None:
        """Release the store's parked events once this entity is in place.

        ``incident_created`` for a first sighting waits in the store until the
        entity it names exists (issue #249). Home Assistant writes the first
        state synchronously right after this method returns, so the release is
        scheduled one loop turn out rather than called here: a ``@callback``
        bus listener that reads ``states.get(entity_id)`` on the event then
        finds the alert's attributes, which is what a kiosk pop-up wants. An
        entity restored from the registry at boot has nothing parked, so for
        it the call is a no-op.
        """
        await super().async_added_to_hass()
        self.hass.loop.call_soon(
            self.coordinator.async_release_events, self._alert_id, self.entity_id
        )

    @property
    def _alert(self) -> CAPAlert | None:
        alerts = self.coordinator.data or {}
        return alerts.get(self._alert_id)

    @property
    def name(self) -> str | None:
        a = self._alert
        return a.event if a else None

    @property
    def suggested_object_id(self) -> str | None:
        a = self._alert
        uid = self.unique_id
        if not a or not a.event or not uid:
            return None
        return _alert_object_id(uid, a.event)

    @property
    def native_value(self) -> str | None:
        a = self._alert
        return a.severity_normalized if a else None

    @property
    def icon(self) -> str | None:
        a = self._alert
        return a.icon or None if a else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Sparse CAP attributes, trimmed to what the recorder will store.

        The trim runs here rather than in ``normalize`` so the ``CAPAlert``
        keeps the full text the source sent: ``store.process()`` diffs against
        that, and a platform-induced truncation would otherwise show up in
        ``changed_fields`` as if the feed had reworded the alert.
        """
        a = self._alert
        if not a:
            return {}
        attrs = a.to_attributes()
        attrs["incident_platform_version"] = PLATFORM_VERSION
        # From a provider that places alerts (#316): 0 where the alert applies
        # at the position. Left out when it could not be placed, as every
        # attribute with nothing in it is.
        distance = _placement(self.coordinator).get(a.id)
        if distance is not None:
            attrs["distance_km"] = distance
        return fit_to_budget(attrs)
