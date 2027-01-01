"""Validators, schema helpers, and the title rule shared by every provider.

Anything here is used by two or more provider modules (or by the options
flow). Provider-specific validators and selectors live next to the steps that
render them.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Mapping
from typing import Any

import aiohttp
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import AbortFlow
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.instance_id import async_get as async_get_instance_id
from homeassistant.helpers.selector import EntitySelector, EntitySelectorConfig

from ..const import (
    CONF_COUNTRY,
    CONF_COUNTRY_ENTITY,
    CONF_GPS_LOC,
    CONF_PROVIDER,
    CONF_PROVINCE,
    CONF_REGION_LABELS,
    CONF_REGIONS,
    CONF_SOURCE_ID,
    CONF_TRACKER_ENTITY,
    CONF_ZONE_ID,
    CONFIG_FLOW_TIMEOUT,
    HA_ONBOARDING_LATITUDE,
    HA_ONBOARDING_LONGITUDE,
    METEOALARM_COUNTRY_NAMES,
    WMO_SOURCE_NAMES,
    user_agent_for,
)
from ..providers import get_provider
from ..schema import vol

_GPS_RE = re.compile(r"^-?\d+\.?\d*\s*,\s*-?\d+\.?\d*$")
# One area-code prefix. Deliberately not numeric-only: the filter compares
# against every geocode scheme a feed publishes, which includes alphabetic ones
# (NWS ``UGC`` "OHZ049", MeteoAlarm ``EMMA_ID`` "DE123"), so a digits-only rule
# would make the feature China-specific.
_GEOCODE_PREFIX_RE = re.compile(r"^[A-Za-z0-9:_.-]{1,32}$")

# Provider-specific option fields are appended to the shared ones in this
# shape, keyed in render order.
OptionsSchema = dict[Any, Any]


def compute_scope_key(data: Mapping[str, Any]) -> str:
    """Canonical identity of the location an entry watches (issue #130).

    Used as the config entry's unique ID, so two entries asking the same
    upstream question abort as ``already_configured`` rather than doubling the
    polling, the devices and every alert entity.

    Every scope component present participates, rather than the first one
    matching: a WMO entry is a source *and* a location, a MeteoAlarm entry a
    country *and* a region set, and collapsing either to one component would
    call two genuinely different entries the same.

    Canonicalization is the whole job, since the same scope can be typed
    several ways. Multi-value fields are sorted (``OHC049,OHC035`` and
    ``OHC035,OHC049`` are one scope), and the single-value fields arrive
    already normalized: ``_validate_gps`` round-trips through ``float`` and
    ``_validate_zone`` upper-cases.

    Deliberately built from ``data`` alone. Behavior options — polling
    interval, language, marine exclusion, geocode prefixes — are not identity:
    they change after creation without changing which feed and area the entry
    watches, and the WMO setup flow writes its prefix straight to ``options``.
    (Issue #130 lists prefixes among the fields to sort; that predates their
    move out of entry data.)
    """
    provider = str(data.get(CONF_PROVIDER, "")).strip()
    parts: list[str] = [provider]

    def add(label: str, value: Any) -> None:
        if value:
            parts.extend((label, str(value).strip()))

    add("source", data.get(CONF_SOURCE_ID))
    add("country_source", data.get(CONF_COUNTRY_ENTITY))
    add("tracker", data.get(CONF_TRACKER_ENTITY))
    add("gps", data.get(CONF_GPS_LOC))
    zones = str(data.get(CONF_ZONE_ID, "") or "")
    add("zone", ",".join(sorted(z.strip() for z in zones.split(",") if z.strip())))
    add("province", data.get(CONF_PROVINCE))
    add("country", data.get(CONF_COUNTRY))
    regions = data.get(CONF_REGIONS) or ()
    add("regions", ",".join(sorted(str(r).strip() for r in regions)))

    # A worldwide GDACS entry has no scope component at all, and "everything"
    # is a scope: without this two of them would key on the bare provider,
    # which is the right answer for the wrong reason.
    if len(parts) == 1:
        parts.append("global")
    return ":".join(parts)


class PendingOptionsFlow(OptionsFlow):
    """An options flow that can hold a submission while a further step asks.

    The shared ``init`` step validates and tidies what the form gave it. When
    a provider's ``prepare_options`` names a step to show before saving, the
    options wait here, and that step, which the provider's own mixin defines,
    saves them with ``_async_save_pending`` or sends the user back to ``init``.
    The form as it was submitted waits here too, so that going back shows
    what the user entered and not what is stored.
    """

    _pending_options: dict[str, Any] | None = None
    _pending_input: dict[str, Any] | None = None

    def _async_save_pending(self) -> ConfigFlowResult:
        """Save the options a further step was asked about."""
        pending, self._pending_options = self._pending_options, None
        return self.async_create_entry(title="", data=pending or {})


class ScopedEntryFlowMixin(ConfigFlow):
    """Create and update entries through the scope key, never around it.

    Every provider's steps go through these two helpers instead of calling
    ``async_create_entry`` / ``async_update_and_abort`` directly, so the
    duplicate check cannot be forgotten on one of the eighteen create paths —
    which is how the integration shipped without it at all.
    """

    async def _async_validate_scope(self, data: Mapping[str, Any]) -> str | None:
        """Ask the provider whether this scope will ever produce alerts.

        Called from the step that *collects* the scope-bearing value rather
        than from entry creation, because that is the only place with a form to
        report on: several create paths are menu clicks with no field to attach
        an error to, and each of those inherits a value an earlier form already
        put through here.

        Its own timeout, well under the coordinator's: a setup form that hangs
        for the full poll timeout is its own failure mode. Anything that fails
        to answer degrades to ``cannot_connect``, which re-renders the form
        rather than blocking a scope that may be perfectly good.
        """
        provider = get_provider(str(data.get(CONF_PROVIDER, "")))
        user_agent = await self._async_user_agent()
        try:
            async with asyncio.timeout(CONFIG_FLOW_TIMEOUT):
                return await provider.async_validate_config(
                    async_get_clientsession(self.hass), data, user_agent=user_agent
                )
        except (TimeoutError, aiohttp.ClientError, ValueError):
            return "cannot_connect"

    async def _async_user_agent(self) -> str:
        """The User-Agent the coordinator sends, for requests made from a flow."""
        return user_agent_for(await async_get_instance_id(self.hass))

    @callback
    def _abort_if_scope_configured(self, key: str, allow: str | None = None) -> None:
        """Abort when any existing entry already watches ``key``.

        ``_abort_if_unique_id_configured`` only sees entries that *have* a
        unique id, and an entry can legitimately have none: the setup backfill
        skips one whose key is already taken, and only retries at the next
        setup. Delete the entry holding the key and its twin is invisible until
        a restart — a duplicate walks straight through, which is exactly what
        happened on the dev instance the day this landed.

        So the scope is recomputed from every entry's data rather than read off
        its unique id. That is authoritative whatever state the backfill is in,
        and it costs one dict build per entry on a form submission.

        ``allow`` exempts one entry id, for reconfigure: an edit is expected to
        arrive at a key, including the one the entry already holds.
        """
        for entry in self._async_current_entries(include_ignore=False):
            if entry.entry_id == allow:
                continue
            if compute_scope_key(entry.data) == key:
                raise AbortFlow("already_configured")

    async def _async_create_scoped_entry(
        self,
        data: dict[str, Any],
        options: Mapping[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Create an entry, aborting if its scope is already configured.

        ``options`` is for the one mode that sets a behavior option at creation
        time (WMO's geocode narrowing); it takes no part in the key.
        """
        key = compute_scope_key(data)
        await self.async_set_unique_id(key)
        self._abort_if_unique_id_configured()
        self._abort_if_scope_configured(key)
        if options is not None:
            return self.async_create_entry(
                title=_compute_device_title(data), data=data, options=options
            )
        return self.async_create_entry(title=_compute_device_title(data), data=data)

    async def _async_update_scoped_entry(
        self,
        entry: ConfigEntry,
        data: dict[str, Any],
        options: Mapping[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Rewrite an entry's scope, aborting if another entry already holds it.

        A reconfigure is *expected* to change the key, so the check has to
        exempt the entry being edited — ``_abort_if_unique_id_configured``
        would match it against itself and refuse every no-op edit.
        """
        key = compute_scope_key(data)
        await self.async_set_unique_id(key)
        self._abort_if_scope_configured(key, allow=entry.entry_id)
        if options is not None:
            return self.async_update_and_abort(
                entry,
                unique_id=key,
                data=data,
                options=options,
                title=_compute_device_title(data),
            )
        return self.async_update_and_abort(
            entry,
            unique_id=key,
            data=data,
            title=_compute_device_title(data),
        )


def _home_gps(hass: HomeAssistant) -> str | None:
    """HA's home location as a ``"lat,lon"`` string, or ``None`` if unset.

    Prefill for every GPS-coordinate step (issue #128): Home Assistant already
    knows where the user lives, so the common case becomes pressing Submit
    rather than going to look up a coordinate.

    Returns ``None`` — not an empty string — when there is no usable home, so
    callers can hand it straight to ``_gps_schema`` and get a field with no
    default at all, exactly as before this existed. An empty-string default
    would render the same but let a blank submission through as ``""``, which
    reaches ``_validate_gps`` as ``invalid_gps`` instead of the frontend's own
    "required" complaint.

    Both unset sentinels are rejected; see ``HA_ONBOARDING_LATITUDE``. The
    format matches what ``_validate_gps`` emits, so a prefilled value the user
    accepts unchanged round-trips to itself and keys the same scope.
    """
    lat = hass.config.latitude
    lon = hass.config.longitude
    if not lat and not lon:
        return None
    if lat == HA_ONBOARDING_LATITUDE and lon == HA_ONBOARDING_LONGITUDE:
        return None
    return f"{lat},{lon}"


def _gps_schema(default: str | None = None) -> vol.Schema:
    """Schema with a single ``"lat,lon"`` text field.

    Shared by every provider's GPS-coordinate step, mirroring
    ``_tracker_schema``. ``default`` is the home location in setup flows and
    the stored value in reconfigure flows; ``None`` renders an empty required
    field.
    """
    if default is not None:
        key: Any = vol.Required(CONF_GPS_LOC, default=default)
    else:
        key = vol.Required(CONF_GPS_LOC)
    return vol.Schema({key: str})


def _tracker_schema(default: str | None = None) -> vol.Schema:
    """Schema with a single ``device_tracker`` entity selector.

    Shared by every provider's GPS-tracker step. ``default`` carries the
    current entity id forward in reconfigure flows.
    """
    if default is not None:
        key: Any = vol.Required(CONF_TRACKER_ENTITY, default=default)
    else:
        key = vol.Required(CONF_TRACKER_ENTITY)
    return vol.Schema(
        {key: EntitySelector(EntitySelectorConfig(domain="device_tracker"))}
    )


# What an entry by coordinates is named for, in place of the coordinates.
_GPS_TITLE = "location"


def _compute_device_title(data: Mapping[str, Any], *, coordinates: bool = False) -> str:
    """Derive entry title from config data.

    An entry located by coordinates is not named for them. Home Assistant
    prints an entry's title in its own log whenever setup has to be tried
    again, a repair names its entry by it, and both are things people copy
    into a bug report. ``coordinates=True`` gives the title such an entry had
    before, for ``retitle_gps_entry`` to recognise one that still has it.
    """
    provider = data[CONF_PROVIDER].upper()
    gps = str(data.get(CONF_GPS_LOC)) if coordinates else _GPS_TITLE
    if data[CONF_PROVIDER] == "wmo":
        source_id = data.get(CONF_SOURCE_ID, "unknown")
        source_name = WMO_SOURCE_NAMES.get(source_id, source_id)
        if CONF_GPS_LOC in data:
            location = f"{source_name} ({gps})"
        elif CONF_TRACKER_ENTITY in data:
            location = f"{source_name} ({data[CONF_TRACKER_ENTITY].split('.')[-1]})"
        else:
            location = source_name
    elif data[CONF_PROVIDER] == "gdacs":
        # "Global" is a real scope here, not a missing one — the GDACS index is
        # worldwide, so an entry with no location filter is fully configured
        # and must not fall through to the "Unknown" default.
        if CONF_TRACKER_ENTITY in data:
            location = data[CONF_TRACKER_ENTITY].split(".")[-1]
        else:
            location = gps if CONF_GPS_LOC in data else "Global"
    elif CONF_COUNTRY_ENTITY in data:
        # MeteoAlarm fully-mobile mode: country follows a source entity, so
        # there is no static location — surface the tracker name as "auto".
        location = f"auto: {data[CONF_TRACKER_ENTITY].split('.')[-1]}"
    elif CONF_ZONE_ID in data:
        location = data[CONF_ZONE_ID]
    elif CONF_GPS_LOC in data:
        location = gps
    elif CONF_TRACKER_ENTITY in data:
        location = data[CONF_TRACKER_ENTITY].split(".")[-1]
    elif CONF_PROVINCE in data:
        location = data[CONF_PROVINCE]
    elif CONF_REGIONS in data:
        country_code = data.get(CONF_COUNTRY, "")
        country_name = METEOALARM_COUNTRY_NAMES.get(country_code, country_code)
        labels = data.get(CONF_REGION_LABELS) or {}
        if labels:
            sorted_labels = sorted(labels.values())
            # Counted from the authoritative selection, not the label map:
            # a legacy entry may carry fewer labels than selected regions.
            extra = len(data[CONF_REGIONS]) - 1
            suffix = f" +{extra}" if extra > 0 else ""
            location = f"{country_code} — {sorted_labels[0]}{suffix}"
        else:
            count = len(data[CONF_REGIONS])
            location = f"{country_name} — {count} regions"
    elif CONF_COUNTRY in data:
        code = data[CONF_COUNTRY]
        location = METEOALARM_COUNTRY_NAMES.get(code, code)
    else:
        location = "Unknown"
    return f"CAP Alerts {provider} ({location})"


@callback
def retitle_gps_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Rename an entry still named for its coordinates. Says whether it was.

    Only a title that is exactly the one the flow gave it: a title the user
    chose is theirs, whatever it says.
    """
    if not entry.data.get(CONF_GPS_LOC) or CONF_PROVIDER not in entry.data:
        return False
    if entry.title != _compute_device_title(entry.data, coordinates=True):
        return False
    hass.config_entries.async_update_entry(
        entry, title=_compute_device_title(entry.data)
    )
    return True


def _validate_gps(value: str) -> tuple[str, str | None]:
    """Validate GPS string. Returns (cleaned, error_key_or_None)."""
    if not _GPS_RE.match(value):
        return value, "invalid_gps"
    parts = value.split(",")
    try:
        lat = float(parts[0].strip())
        lon = float(parts[1].strip())
    except ValueError:
        return value, "invalid_gps"
    if not (-90 <= lat <= 90) or not (-180 <= lon <= 180):
        return value, "invalid_gps"
    return f"{lat},{lon}", None


def _validate_geocode_prefixes(value: str) -> tuple[list[str], str | None]:
    """Parse a comma-separated area-code prefix list.

    Returns ``(prefixes, error_key_or_None)``. Empty input is *valid* and
    yields ``[]`` — this is an optional narrowing, and clearing the field is
    how a user turns it back off. Tokens are stripped, empties dropped, and
    duplicates collapsed order-preservingly. Stored verbatim rather than
    upper-cased so the user's input stays recognisable when the form is
    re-rendered; the filter casefolds at comparison time.
    """
    prefixes: list[str] = []
    for token in value.split(","):
        cleaned = token.strip()
        if not cleaned:
            continue
        if not _GEOCODE_PREFIX_RE.match(cleaned):
            return [], "invalid_geocode_prefix"
        if cleaned not in prefixes:
            prefixes.append(cleaned)
    return prefixes, None
