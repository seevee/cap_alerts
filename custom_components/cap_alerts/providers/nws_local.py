"""What Home Assistant supplies an NWS entry so that it can run in local mode (#316).

The provider (``nws.py``) knows how to poll in local mode and holds nothing
of Home Assistant's. This module is the other half: for one config entry it
takes up the installation's lock records (``nws_lock_data.py``), which every
entry in local mode shares, hands the provider the shared zone dataset
(``nws_zone_data.py``) on each poll, writes the lock records down when a
poll has made or taken up one, and lets go of everything when the entry is
unloaded.

It also tells the lock records two things only Home Assistant knows. Which
entries use them, with their radius and their setting for remembering, so
that a record drawn suits every entry. And where the installation's fixed
points are: the configured home, the fixed locations of entries in local
mode, and every zone. A record is seeded on each, so that every device
arriving at a house ends on the same record.

The dataset is not read at setup. It is read on the first poll, in the
executor, and a poll made without one fails with the reason; the provider
never falls back to asking by point.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant, callback

from ..const import (
    CONF_GPS_LOC,
    CONF_LOCAL_ZONES,
    CONF_PROVIDER,
    CONF_RADIUS_KM,
    CONF_REMEMBER_LOCKS,
    CONF_TRACKER_ENTITY,
    CONF_ZONE_ID,
    DEFAULT_RADIUS_KM,
    DOMAIN,
)
from . import ProviderError
from .gps import parse_gps
from .nws import LocalZones, NWSProvider
from .nws_lock_data import async_get_lock_data
from .nws_matching import matching_zones, nearby_zones
from .nws_offset import LockStore
from .nws_zone_data import ZoneDataUnavailableError, async_get_zone_data
from .nws_zones import ZoneSet


def local_mode(
    data: Mapping[str, Any], options: Mapping[str, Any]
) -> tuple[bool, bool]:
    """Whether an entry runs in local mode, and whether it remembers lock records.

    Local mode is for an NWS entry located by coordinates, fixed or a
    tracker's, with the option on. Both values are captured when the entry
    is set up, so a change to either needs a reload; the radius and the
    hysteresis are read on every poll and need none.

    Remembering is a tracker's setting. A fixed location has no such option
    and asks for nothing to be remembered: its own record is in force or
    seeded, and those are always kept. The records are shared, so they are
    remembered when any tracker entry asks for it.
    """
    runs = (
        data.get(CONF_PROVIDER) == "nws"
        and bool(options.get(CONF_LOCAL_ZONES))
        and not data.get(CONF_ZONE_ID)
        and bool(data.get(CONF_GPS_LOC) or data.get(CONF_TRACKER_ENTITY))
    )
    tracker = bool(data.get(CONF_TRACKER_ENTITY))
    return runs, tracker and bool(options.get(CONF_REMEMBER_LOCKS, True))


def _radius_km(options: Mapping[str, Any]) -> float:
    """An entry's radius as the lock records need it: a plain, usable number."""
    value = options.get(CONF_RADIUS_KM, DEFAULT_RADIUS_KM)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return DEFAULT_RADIUS_KM
    # The comparison is false for NaN. No two places are farther apart than
    # the ceiling, which is the provider's as well.
    return min(float(value), 20_000.0) if value >= 0.0 else DEFAULT_RADIUS_KM


# Who holds the zone dataset while a form checks a scope against it.
_FORM_HOLDER = "form"


async def async_local_scope_error(
    hass: HomeAssistant,
    data: Mapping[str, Any],
    options: Mapping[str, Any] | None = None,
) -> str | None:
    """Whether a scope can run in local mode, checked here and never with NWS.

    The form's twin of ``NWSProvider.async_validate_config``, for the entry
    that is about to ask by zone list: asking NWS whether it serves a point
    would send the point. Returns a ``strings.json`` error key or ``None``.

    ``zone_data_unavailable`` when the dataset is not on this system or
    cannot be used: local mode never falls back to asking by point, so an
    entry made without it would fail every poll. For a fixed position,
    ``point_not_served`` when the position is in no zone and none is within
    the entry's radius, so the entry could never have an alert. That is what
    NWS answers for a position typed with a sign missing. A tracker has no
    position to check yet.

    The dataset is read as the entry will read it and let go of again, so a
    form leaves nothing in memory.
    """
    zone_data = async_get_zone_data(hass)
    try:
        zones = await zone_data.async_acquire(_FORM_HOLDER)
        gps = data.get(CONF_GPS_LOC)
        if not gps:
            return None
        position = parse_gps(str(gps))
        if position is None:
            return "invalid_gps"
        lat, lon = position
        reach = _radius_km(options or {})

        def served() -> bool:
            # At radius 0 nothing is nearby: the position has to be in a
            # zone, within the tolerance placing an alert allows it.
            return bool(matching_zones(zones, lat, lon)) or bool(
                nearby_zones(zones, lat, lon, reach)
            )

        return None if await hass.async_add_executor_job(served) else "point_not_served"
    except ZoneDataUnavailableError:
        return "zone_data_unavailable"
    except ValueError:
        return "invalid_gps"
    finally:
        zone_data.release(_FORM_HOLDER)


@callback
def async_fixed_points(hass: HomeAssistant) -> list[tuple[float, float]]:
    """The places this installation has configured, the most important first.

    The home set in Home Assistant, then the fixed location of each entry in
    local mode, then every zone by its entity id. All of it is already kept
    by Home Assistant. Anything that is not a pair of numbers is left out;
    the lock records check the rest. A home at 0, 0 is one never set.
    """
    points: list[tuple[float, float]] = []

    def add(lat: Any, lon: Any) -> None:
        for value in (lat, lon):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return
        if (lat, lon) != (0.0, 0.0) and (lat, lon) not in points:
            points.append((float(lat), float(lon)))

    add(hass.config.latitude, hass.config.longitude)
    for entry in hass.config_entries.async_entries(DOMAIN):
        if (
            local_mode(entry.data, entry.options)[0]
            and CONF_TRACKER_ENTITY not in entry.data
        ):
            position = parse_gps(str(entry.data.get(CONF_GPS_LOC, "")))
            if position is not None:
                add(*position)
    for state in sorted(hass.states.async_all("zone"), key=lambda s: s.entity_id):
        add(state.attributes.get("latitude"), state.attributes.get("longitude"))
    return points


class NWSLocalHost:
    """One entry's zone data and its use of the lock records, for its provider."""

    def __init__(
        self, hass: HomeAssistant, entry_id: str, *, remember: bool = True
    ) -> None:
        """Bind to the entry; nothing is read until ``async_attach``."""
        self._hass = hass
        self._entry_id = entry_id
        self._remember = remember
        self._locks: LockStore | None = None
        self._provider: NWSProvider | None = None
        self._detached = False

    async def async_attach(self, provider: NWSProvider) -> None:
        """Take up the lock records and give the provider what local mode needs.

        Never raises for anything in the file: a damaged one is repaired
        (``nws_lock_data.py``).
        """
        self._locks = await async_get_lock_data(self._hass).async_acquire(
            self._entry_id
        )
        # Every entry in local mode is claimed now, not at its own first
        # poll, so that a record drawn by whichever polls first suits them
        # all. A disabled entry counts: it uses the records when it returns.
        claimed = False
        for entry in self._hass.config_entries.async_entries(DOMAIN):
            runs, remember = local_mode(entry.data, entry.options)
            if runs:
                claimed = claimed or entry.entry_id == self._entry_id
                self._locks.claim(
                    entry.entry_id,
                    radius_km=_radius_km(entry.options),
                    remember=remember,
                )
            else:
                # Local mode was switched off for it: its radius no longer
                # has a say in what is drawn.
                self._locks.release(entry.entry_id)
        if not claimed:
            self._locks.claim(self._entry_id, radius_km=0.0, remember=self._remember)
        self._provider = provider
        provider.local = LocalZones(
            zones=self._async_zones,
            locks=self._locks,
            after_lock=self._async_lock_settled,
            owner=self._entry_id,
            fixed_points=self._fixed_points,
            remember=self._remember,
        )

    def _fixed_points(self) -> list[tuple[float, float]]:
        return async_fixed_points(self._hass)

    async def _async_zones(self) -> ZoneSet:
        """The dataset for this poll, read from disk if nobody holds it yet."""
        if self._detached:
            # A poll still running as the entry unloads must not take the
            # dataset up again: nothing would let go of it.
            raise ProviderError("NWS local mode: the entry is being unloaded")
        zone_data = async_get_zone_data(self._hass)
        try:
            zones = await zone_data.async_acquire(self._entry_id)
        except ZoneDataUnavailableError as err:
            raise ProviderError(str(err)) from err
        if self._detached:
            # The entry was unloaded while the file was being read.
            zone_data.release(self._entry_id)
            raise ProviderError("NWS local mode: the entry is being unloaded")
        return zones

    @callback
    def _async_lock_settled(self) -> None:
        """Schedule a write if the poll made a record or took up another."""
        if self._locks is not None and not self._detached:
            async_get_lock_data(self._hass).async_save_if_changed()

    async def async_detach(self) -> None:
        """Write the lock records now and let go of the dataset, at unload."""
        self._detached = True
        if self._provider is not None:
            self._provider.local = None
        async_get_zone_data(self._hass).release(self._entry_id)
        if self._locks is not None:
            await async_get_lock_data(self._hass).async_release(self._entry_id)
