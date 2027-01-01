"""CAP Alerts — one entity per active weather alert.

Home Assistant packs every alert of a single-entity integration into one
attribute blob and stops recording it at 16 KB. This integration gives each
active alert its own sensor instead. The state is a normalized severity and
the attributes are the alert's CAP 1.2 fields, whatever feed it came from.

One config entry watches one scope (a zone, province, country, district or
GPS point) on one provider. Each poll runs the same pipeline:

    provider.async_fetch()   feed-specific parsing → list[CAPAlert]  (providers/)
    normalize_alerts()       severity tiers, lifecycle phase        (normalize.py)
    store.process()          diff against the last poll, fire events (store.py)
    _sync_alert_entities()   create and remove the per-alert sensors (sensor.py)

``model.py`` holds the ``CAPAlert`` dataclass every provider produces, and
``conventions.py`` the per-source table (marine prefixes, terminal tokens,
severity derivations) that keeps the provider modules free of special cases.

This module does the per-instance and per-entry wiring: the shared geometry
store and CAP body cache, the geometry REST view and websocket command, the
coordinator that owns the poll and the optional NAAD stream, the per-entry
restore file that carries each live alert's lifecycle fields across a
restart, the repairs issues an entry's config owes, and the reload rules when
options change.
"""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import CoreState, Event, HomeAssistant, callback
from homeassistant.helpers.instance_id import async_get as async_get_instance_id

from .const import (
    CONF_PROVIDER,
    CONF_TIMEOUT,
    DEFAULT_TIMEOUT,
    DOMAIN,
    PLATFORMS,
    user_agent_for,
)
from .coordinator import AlertsDataUpdateCoordinator
from .flows.common import compute_scope_key, retitle_gps_entry
from .geometry_store import GeometryStore
from .issues import async_delete_issues, async_sync_issues
from .providers import get_provider
from .providers.cap_content_cache import CAPContentCache
from .providers.nws import NWSProvider
from .providers.nws_local import NWSLocalHost, local_mode
from .providers.nws_lock_data import async_get_lock_data
from .providers.nws_zone_fetch import async_remove_zone_data
from .restore import AlertRestoreStore
from .views import CapAlertsCollectionView, CapAlertsGeometryView
from .websocket import async_register as async_register_ws

_LOGGER = logging.getLogger(__name__)

type CAPAlertsConfigEntry = ConfigEntry[AlertsDataUpdateCoordinator]


@callback
def _async_ensure_scope_key(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Backfill the scope key on an entry created before issue #130.

    The flow now sets it at creation, but every entry that already exists has
    ``unique_id is None`` and would go on colliding with nothing — the
    duplicate guard would protect new installs only. Setting it at setup is
    what makes the guard retroactive.

    A key already held by another entry is left unset rather than forced:
    Home Assistant logs an error and re-indexes on a duplicate, and these are
    exactly the pre-existing duplicates the feature is meant to prevent, which
    nothing here can safely merge. One warning names both so the user can
    delete the one they don't want.
    """
    if entry.unique_id is not None:
        return
    key = compute_scope_key(entry.data)
    existing = hass.config_entries.async_entry_for_domain_unique_id(DOMAIN, key)
    if existing is not None:
        # The key is not printed: for an entry by coordinates it holds them.
        _LOGGER.warning(
            "%s duplicates %s: both watch the same place. Delete one — until "
            "then neither is protected from a third",
            entry.title,
            existing.title,
        )
        return
    hass.config_entries.async_update_entry(entry, unique_id=key)


async def async_setup_entry(hass: HomeAssistant, entry: CAPAlertsConfigEntry) -> bool:
    """Set up CAP Alerts from a config entry."""
    # First, so that nothing below names the entry by its coordinates.
    retitle_gps_entry(hass, entry)
    _async_ensure_scope_key(hass, entry)
    # Before the first refresh: once the legacy NAAD host retires, a feed
    # source pinned to it fails every first refresh, and the repair card is
    # the only thing that will say why, so it must not wait on a successful
    # setup (issue #163).
    async_sync_issues(hass, entry)
    user_agent = user_agent_for(await async_get_instance_id(hass))

    domain_data = hass.data.setdefault(DOMAIN, {})
    if "geometry_store" not in domain_data:
        domain_data["geometry_store"] = GeometryStore()
    if "cap_content_cache" not in domain_data:
        domain_data["cap_content_cache"] = CAPContentCache()
    if not domain_data.get("registered"):
        hass.http.register_view(CapAlertsGeometryView(domain_data["geometry_store"]))
        domain_data["collection_view"] = CapAlertsCollectionView(
            hass, domain_data["geometry_store"]
        )
        hass.http.register_view(domain_data["collection_view"])
        async_register_ws(hass)
        domain_data["registered"] = True

    provider = get_provider(entry.data[CONF_PROVIDER])
    if not domain_data.get("nws_locks_checked"):
        # Once a run, at the first entry set up: lock records set aside when
        # the last entry in local mode was removed go after their time. An
        # entry in local mode, even a disabled one, keeps them.
        domain_data["nws_locks_checked"] = True
        if not any(
            local_mode(other.data, other.options)[0]
            for other in hass.config_entries.async_entries(DOMAIN)
        ):
            await async_get_lock_data(hass).async_drop_if_expired()
    # NWS local mode (#316): the entry's lock records and the zone dataset,
    # in place before the first poll. Captured here, so a change to either
    # value reloads the entry (``_async_entry_updated``).
    local, remember = local_mode(entry.data, entry.options)
    domain_data.setdefault("nws_local", {})[entry.entry_id] = (local, remember)
    if local and isinstance(provider, NWSProvider):
        host = NWSLocalHost(hass, entry.entry_id, remember=remember)
        await host.async_attach(provider)
        entry.async_on_unload(host.async_detach)
    coordinator = AlertsDataUpdateCoordinator(
        hass,
        entry,
        provider,
        user_agent,
        domain_data["geometry_store"],
        domain_data["cap_content_cache"],
        restore_store=AlertRestoreStore(hass, entry.entry_id),
    )
    # Restore first, so the first refresh reconciles against the saved set
    # (issue #350).
    await coordinator.async_restore()
    # Core leaves "starting" only once every entry's setup returns, so at boot
    # the first fetch runs in the background rather than holding the banner
    # for the slowest source (issue #404). Added or reloaded on a running
    # instance, it still blocks: a bad scope then fails as ConfigEntryNotReady
    # where the user can see it, and the retry restores again.
    booting = hass.state is not CoreState.running
    if not booting:
        await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    # The push ingest (a no-op for a polling entry) starts once a first
    # refresh has seeded the active set from the backfill, so the stream only
    # carries live updates and reconnect gaps.
    if booting:
        _async_first_refresh_in_background(hass, entry, coordinator)
    else:
        await coordinator.async_start_stream()
    entry.async_on_unload(coordinator.async_stop_stream)
    # One immediate write at unload and at shutdown, so the restored
    # ``confirmed_at`` is the last reconciliation rather than the last change.
    entry.async_on_unload(coordinator.async_save_restore_state)

    # ``async_listen``, not ``async_listen_once``: the stop event fires once
    # anyway, and unsubscribing a once-listener after it fired logs an error.
    async def _async_save_on_stop(_event: Event) -> None:
        await coordinator.async_save_restore_state()

    entry.async_on_unload(
        hass.bus.async_listen(EVENT_HOMEASSISTANT_STOP, _async_save_on_stop)
    )
    entry.async_on_unload(entry.add_update_listener(_async_entry_updated))
    return True


@callback
def _async_first_refresh_in_background(
    hass: HomeAssistant,
    entry: CAPAlertsConfigEntry,
    coordinator: AlertsDataUpdateCoordinator,
) -> None:
    """Run the boot-time first fetch as an entry task, and start the stream after it.

    A failed fetch leaves the entities unavailable and retries on the short
    backoff the coordinator applies until it has data. The stream waits for
    whichever fetch lands first, not just this one. A tracker or
    country-entity entry fetches once those resolve, so normal boot ordering is
    not a failure.
    """
    if coordinator.streaming:
        started = False

        @callback
        def _start_stream_once_seeded() -> None:
            nonlocal started
            if started or coordinator.data is None:
                return
            started = True
            entry.async_create_background_task(
                hass,
                coordinator.async_start_stream(),
                f"{DOMAIN} stream start {entry.entry_id}",
            )

        entry.async_on_unload(coordinator.async_add_listener(_start_stream_once_seeded))

    async def _first_refresh() -> None:
        await coordinator.async_wait_for_scope_entities()
        await coordinator.async_refresh()

    entry.async_create_background_task(
        hass, _first_refresh(), f"{DOMAIN} first refresh {entry.entry_id}"
    )


async def async_unload_entry(hass: HomeAssistant, entry: CAPAlertsConfigEntry) -> bool:
    """Unload a config entry."""
    if view := hass.data.get(DOMAIN, {}).get("collection_view"):
        view.forget(entry.entry_id)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Clear the repairs and the restore file of an entry that is being deleted."""
    async_delete_issues(hass, entry)
    await AlertRestoreStore(hass, entry.entry_id).async_remove()
    hass.data.get(DOMAIN, {}).get("nws_local", {}).pop(entry.entry_id, None)
    # The NWS zone dataset is kept for the entries in local mode. It goes
    # with the last of them, and with the integration's last entry whatever
    # that entry was, so nothing is left behind when the integration is. An
    # entry that is disabled still counts: it needs the file when it returns.
    # Turning local mode off keeps the file, since it may be turned on again.
    others = [
        other
        for other in hass.config_entries.async_entries(DOMAIN)
        if other.entry_id != entry.entry_id
    ]
    was_local = local_mode(entry.data, entry.options)[0]
    still_used = any(local_mode(other.data, other.options)[0] for other in others)
    # The lock records of the entries in local mode (#316), one file for all
    # of them. Every entry that goes gives up its record in force, including
    # one that has left local mode, and the records stay for an entry added
    # again. When the last entry with a part in the file goes, it is marked
    # with the day and kept 90 days; removing an entry that never used local
    # mode leaves it as it was (``nws_lock_data.py``).
    await async_get_lock_data(hass).async_forget(
        entry.entry_id, was_local=was_local, others_local=still_used
    )
    unused = not still_used and (was_local or not others)
    if unused and await async_remove_zone_data(hass):
        _LOGGER.info("nws: removed the zone data file; no entry uses local mode")


async def _async_entry_updated(
    hass: HomeAssistant, entry: CAPAlertsConfigEntry
) -> None:
    """Apply an entry update, reloading only when the change requires it.

    This listener is the **sole** owner of reload decisions. The reconfigure
    flow deliberately calls ``async_update_and_abort`` rather than
    ``async_update_reload_and_abort``: pairing a reloading flow method with an
    update listener reloads the entry twice and can race, which Home Assistant
    deprecated in 2026.6 and makes an error in 2026.12. So anything the flow
    used to reload for has to be recognised here instead.

    Cheap options — poll interval, timeout — are applied in place. That is the
    reason the listener exists at all rather than reloading unconditionally:
    a reload tears down and re-establishes the ECCC NAAD stream socket, which
    is far too heavy a price for nudging a scan interval.
    """
    # First, so a feed-source change — which reloads nothing — still
    # re-evaluates the sunset repairs (issue #163).
    async_sync_issues(hass, entry)
    coordinator: AlertsDataUpdateCoordinator = entry.runtime_data
    # A reconfigure rewrites entry data — provider, location, source, filter
    # mode — all of which are read once when the coordinator is constructed.
    # Nothing short of a rebuild picks them up.
    if coordinator.entry_data_changed(entry):
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    # Toggling real-time ingestion changes wiring captured when the coordinator
    # was built (the ingest, the poll-vs-resync interval), so a clean reload is
    # simpler and safer than in-place re-wiring.
    if coordinator.streaming_enabled(entry) != coordinator.streaming:
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    # NWS local mode and its lock-record setting decide what was loaded and
    # handed to the provider at setup (#316).
    captured = hass.data.get(DOMAIN, {}).get("nws_local", {}).get(entry.entry_id)
    if captured is not None and captured != local_mode(entry.data, entry.options):
        hass.config_entries.async_schedule_reload(entry.entry_id)
        return
    coordinator.update_interval = coordinator.resolve_update_interval(entry)
    coordinator.update_timeout(entry.options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT))
    await coordinator.async_request_refresh()
