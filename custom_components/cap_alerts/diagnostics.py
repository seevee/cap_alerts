"""Config-entry diagnostics — the support artifact (issue #134).

The three diagnostic *entities* are dashboard surfaces. This is the other
thing: one download that answers "what is this entry actually doing" without
asking a reporter to enable debug logging and paste back a wall of text.

Two rules shape what lands in the payload.

**Nothing that has to be re-derived.** Everything here is read off the
coordinator as it stands. In particular the *resolved* config — tracker to
coordinates, country entity to ISO-2, language ``auto`` to a concrete tag — is
the pair the last update recorded, never a fresh ``_resolve_config()`` call:
that resolution owns the scope key retention decisions are made against, so
running it here would consume a scope change the next real cycle needs to see.

**Nothing that makes the dump unsafe to paste.** A diagnostics download usually
ends up in a public issue. GPS coordinates, the tracker entity and the
MeteoAlarm country-source entity are redacted wherever they appear, including
inside a provider endpoint built from them and in the last failure message,
which is scrubbed of anything shaped like a coordinate pair before it is
reported. An entry that holds a position (GPS or tracker, whatever mode its
scope reports) places its alerts by it, and for such an entry the dump also
leaves out every field that can name the place: the alerts' geocodes, their
sender and identifier, the senders on each convention row and the values of
the geocode-prefix filter. The alerts are public, so what names one of them
gives its area as well: such an entry's rows carry no id and no entity id, and
their times read past or ahead. An NWS entry in local mode (#316) asks by a list
of zones around an offset position. The list is replaced as a point is, and what
the mode did is reported in one word, small counts and yes or no. Credential
keys go through the same list even though no shipped provider authenticates
today — the first one that does should not have to remember this file exists.

Raw alert bodies are left out: they are large, and geometry is already
externalized (RFC §2.4) for that reason. What each alert contributes is its
lifecycle — id, phase, timestamps, the sender whose dialect applies — which is
what a report about a stuck or missing entity turns on. For an entry that
holds a position the row says whether the alert has an entity and which of its
times have passed, and the convention row's key which dialect applies.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import fields
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import (
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_CLIENT_SECRET,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_PASSWORD,
    CONF_TOKEN,
    CONF_USERNAME,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.redact import REDACTED

from .const import (
    AU_FEEDS,
    BBK_CHANNELS,
    BBK_DASHBOARD_URL,
    BBK_MAPDATA_URL,
    CONF_COUNTRY,
    CONF_COUNTRY_ENTITY,
    CONF_EXCLUDE_MARINE,
    CONF_FEED_SOURCE,
    CONF_GEOCODE_PREFIXES,
    CONF_GPS_LOC,
    CONF_INCLUDE_TEST_MESSAGES,
    CONF_LANGUAGE,
    CONF_PROVIDER,
    CONF_PROVINCE,
    CONF_REGIONS,
    CONF_SOURCE_ID,
    CONF_TIMEOUT,
    CONF_TRACKER_ENTITY,
    CONF_ZONE_ID,
    DEFAULT_FEED_SOURCE,
    DEFAULT_TIMEOUT,
    DEFAULT_WMO_FEED_SOURCE,
    GDACS_RSS_24H_URL,
    GDACS_RSS_CURRENT_URL,
    GEOSPHERE_WARNINGS_URL,
    METEOALARM_COUNTRY_SLUGS,
    PLATFORM_VERSION,
    TWC_REGIONS,
    TWC_SLOT_URL,
)
from .conventions import CONVENTIONS, PipelineStage, SourceConventions, conventions_for
from .model import CAPAlert
from .normalize import _parse_iso, count_by_onset
from .providers.eccc import resolve_feed_urls
from .providers.meteoalarm import METEOALARM_FEED_URL
from .providers.nws import NWS_ALL_BASE, NWS_API_BASE
from .providers.nws_zone_data import async_get_zone_data
from .providers.wmo import wmo_feed_urls

if TYPE_CHECKING:
    from . import CAPAlertsConfigEntry

# Redacted wherever they appear — in entry data, in resolved data, and in a
# built endpoint. The location keys are the ones a reporter cannot take back
# once pasted; the credential keys are the wiring the issue asked for ahead of
# the first provider that needs it.
TO_REDACT = {
    CONF_GPS_LOC,
    CONF_TRACKER_ENTITY,
    CONF_COUNTRY_ENTITY,
    CONF_LATITUDE,
    CONF_LONGITUDE,
    CONF_ACCESS_TOKEN,
    CONF_API_KEY,
    CONF_CLIENT_SECRET,
    CONF_PASSWORD,
    CONF_TOKEN,
    CONF_USERNAME,
}

# The ``stream`` block for an entry with no push ingest, key for key what
# ``NAADIngest.diagnostics`` reports when there is one.
_STREAM_IDLE: dict[str, Any] = {
    "connected": False,
    "endpoint": None,
    "live_documents": 0,
    "last_backfill": None,
    "repository": None,
    "repository_recovered": 0,
}

# Ceiling on the per-alert lifecycle table. A GDACS entry at the green floor
# can carry a few hundred alerts, and this file exists to be pasted into an
# issue — 25 rows is enough to show the shape of what a feed is returning, and
# the count above it stays exact whatever the cap drops.
MAX_ALERT_ROWS = 25

# Location modes, most specific first — the same precedence the entry title
# uses, so MeteoAlarm's fully-mobile mode reports as a country source rather
# than as the tracker it happens to also carry.
_SCOPE_KEYS: tuple[tuple[str, str], ...] = (
    (CONF_COUNTRY_ENTITY, "country_source"),
    (CONF_TRACKER_ENTITY, "tracker"),
    (CONF_GPS_LOC, "gps"),
    (CONF_ZONE_ID, "zone"),
    (CONF_PROVINCE, "province"),
    (CONF_REGIONS, "regions"),
    (CONF_COUNTRY, "country"),
)

# An entry holding either key places its alerts by a position, whatever mode
# ``_scope`` reports: MeteoAlarm's fully-mobile mode reports its country
# source and filters by the tracker it also carries. The position is
# redacted, and these fields of the alerts it holds would give it back
# without a lookup: an alert at the position names its zone, county or
# municipality in its geocodes; a BBK MoWaS sender is the issuing district's
# station code, which the identifier repeats; and a WMO sender can be a
# district observatory. The others name the alert, and its area is public. The
# ``id`` is a hash of what the feed publishes, so hashing each public alert
# finds it, and an ``entity_id`` ends in a hash of the ``id`` and the entry
# id, which is in the name of the downloaded file.
_POSITION_KEYS: tuple[str, ...] = (CONF_TRACKER_ENTITY, CONF_GPS_LOC)
_WITHHELD_FIELDS: tuple[str, ...] = (
    "id",
    "entity_id",
    "geocodes",
    "identifier",
    "sender",
)
# The times of an alert, which such an entry reports as past or ahead. An alert
# is often not the only one with its event and times, but those that share them
# come from one office: of the 627 NWS had active on 2026-12-31, event and
# ``sent`` left one forecast office for 99%, and the event alone for 16%.
_TIME_FIELDS: tuple[str, ...] = ("sent", "onset", "expires", "ends")


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: CAPAlertsConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry."""
    coordinator = entry.runtime_data
    provider = entry.data.get(CONF_PROVIDER, "")
    scope = _scope(entry.data)
    by_position = _by_position(entry.data)
    options = entry.options
    # The prefix filter's values are area codes as well.
    option_keys = (TO_REDACT | {CONF_GEOCODE_PREFIXES}) if by_position else TO_REDACT
    resolved_config = coordinator.resolved_config
    resolved_options = coordinator.resolved_options
    alerts = list((coordinator.data or {}).values())
    now = datetime.now(UTC)
    active, upcoming = count_by_onset(alerts, now)
    entity_ids = _entity_ids(hass, entry, provider)
    # What an NWS entry in local mode did on its last poll (#316), as the
    # provider reports it. ``None`` for every other entry.
    local_state: Mapping[str, Any] | None = getattr(
        coordinator.provider, "local_state", None
    )

    return {
        "entry": {
            "provider": provider,
            "platform_version": PLATFORM_VERSION,
            "scope": scope,
            "data": async_redact_data(dict(entry.data), TO_REDACT),
            "options": async_redact_data(dict(options), option_keys),
            # Only what resolution *changed* — tracker → coordinates, country
            # entity → ISO-2, language "auto" → a concrete tag. For an entry
            # with a static location and a pinned language the resolved pair is
            # the stored one, and repeating it whole would bury the cases where
            # it isn't.
            "resolved": {
                "from_last_update": coordinator.last_update_success_time is not None,
                **_resolved_changes(entry.data, resolved_config, "data"),
                **_resolved_changes(
                    options, resolved_options, "options", redact=option_keys
                ),
            },
        },
        "source": {
            "endpoints": _endpoints(
                provider,
                resolved_config,
                resolved_options,
                # The WMO authority feed is resolved from the registry by the
                # provider on its first poll; read, never resolved here, so a
                # diagnostics download stays off the network.
                authority_url=getattr(coordinator.provider, "authority_feed_url", None),
                by_zone_list=local_state is not None,
            ),
            "feed_source": _feed_source(provider, options),
            # How the WMO authority index is being read (issues #304/#309):
            # its size, and the slower cadence a heavy one takes. ``None``
            # for every other provider and before the first read.
            "authority_index": getattr(coordinator.provider, "authority_index", None),
            # NWS local mode (#316): what was asked, where alerts were placed,
            # and which zone dataset placed them. ``None`` for an entry that
            # is not in local mode.
            "local_mode": _local_mode(hass, local_state),
        },
        # Whether the polygons behind this entry's refs are still in the
        # store (issue #197): has_geometry on an alert row is the ref, and a
        # ref outlives an eviction, so this is where a card's 404 shows up.
        "geometry": _geometry(
            coordinator, entry.entry_id, alerts, exact=not by_position
        ),
        # What the restart restore did (issue #350): records seeded at setup
        # and when the file was last written or scheduled. The count is since
        # setup; a first boot after the upgrade, or a quiet entry, reads 0.
        # The file is written when the alerts change, and the minute an alert
        # began or ended is one of its times, so an entry that holds a
        # position gives the date (UTC) here and in ``last_change``.
        "restore": {
            "seeded_at_boot": coordinator.seeded_at_boot,
            "last_saved": _day(coordinator.last_saved, by_position),
        },
        "update": {
            "success": coordinator.last_update_success,
            "last_success": _iso(coordinator.last_update_success_time),
            "last_change": _day(_iso(coordinator.last_change_time), by_position),
            "last_failure": _iso(coordinator.last_update_failure_time),
            "last_failure_error": _scrub_location(
                coordinator.last_update_failure, resolved_config, zones=by_position
            ),
            "interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator.update_interval
                else None
            ),
            "timeout_seconds": options.get(CONF_TIMEOUT, DEFAULT_TIMEOUT),
        },
        # The ingest reports its own facts; a polling entry gets the same keys
        # at rest, so streaming being off reads as an answer rather than a gap.
        "stream": {
            "enabled": coordinator.streaming,
            **(coordinator.ingest_diagnostics or _STREAM_IDLE),
        },
        "filters": {
            "exclude_marine": options.get(CONF_EXCLUDE_MARINE, False),
            "geocode_prefixes": _prefixes(options, by_position),
            "include_test_messages": options.get(CONF_INCLUDE_TEST_MESSAGES, False),
            "language": {
                "configured": options.get(CONF_LANGUAGE, "auto"),
                "resolved": resolved_options.get(CONF_LANGUAGE),
            },
        },
        "alerts": {
            "total": len(alerts),
            "active": active,
            "upcoming": upcoming,
            # Present only when the cap actually dropped rows.
            **(
                {"truncated": len(alerts) - MAX_ALERT_ROWS}
                if len(alerts) > MAX_ALERT_ROWS
                else {}
            ),
            # Present only for an entry that holds a position, so a field
            # missing from every row reads as held back rather than unsent.
            # Whether an alert has an entity is in ``has_entity`` there.
            **({"withheld": list(_WITHHELD_FIELDS)} if by_position else {}),
            "entries": [
                _alert_row(a, entity_ids.get(a.id), now, places=not by_position)
                for a in alerts[:MAX_ALERT_ROWS]
            ],
        },
        "conventions": _conventions(provider, alerts, senders=not by_position),
    }


def _iso(value: datetime | None) -> str | None:
    """A timestamp as ISO 8601, or ``None``."""
    return value.isoformat() if value is not None else None


def _day(value: str | None, only: bool) -> str | None:
    """An ISO 8601 timestamp, cut to its date when ``only`` the date is wanted."""
    return value[:10] if value and only else value


def _past_or_ahead(value: str | None, now: datetime) -> str:
    """Where a feed's time stands against ``now``; empty when it sent none.

    ``count_by_onset`` splits at the same point, so a row whose ``onset`` reads
    ``ahead`` is one of the alerts counted as upcoming.
    """
    if not value:
        return ""
    at = _parse_iso(value)
    if at is None:
        return "unreadable"
    return "ahead" if at > now else "past"


def _scope(data: Mapping[str, Any]) -> dict[str, Any]:
    """The location question this entry asks, as a mode and its value.

    The value comes from the redacted mapping, so a GPS-mode entry reports
    ``{"mode": "gps", "value": "**REDACTED**"}`` — the mode is the debuggable
    half, and it survives redaction.
    """
    redacted = async_redact_data(dict(data), TO_REDACT)
    for key, mode in _SCOPE_KEYS:
        if data.get(key):
            return {"mode": mode, "value": redacted.get(key)}
    # GDACS with no GPS filter is a fully configured worldwide entry, not a
    # half-configured one.
    return {"mode": "global", "value": None}


def _by_position(data: Mapping[str, Any]) -> bool:
    """Whether the entry places its alerts by a position (GPS or tracker).

    Read off the keys rather than the mode ``_scope`` reports, which puts a
    country source first even when a tracker does the filtering.
    """
    return any(data.get(key) for key in _POSITION_KEYS)


def _prefixes(options: Mapping[str, Any], by_position: bool) -> list[str]:
    """The geocode-prefix filter, or as many redactions for an entry by position.

    A prefix is an area code, and on an entry that holds a position the area
    is the one the position is in. The count stays, so "the filter is set"
    is still answered.
    """
    prefixes = [str(prefix) for prefix in options.get(CONF_GEOCODE_PREFIXES) or []]
    return [REDACTED] * len(prefixes) if by_position else prefixes


def _feed_source(provider: str, options: Mapping[str, Any]) -> str | None:
    """The ``feed_source`` in effect, for the two providers that offer one."""
    if provider == "eccc":
        return str(options.get(CONF_FEED_SOURCE, DEFAULT_FEED_SOURCE))
    if provider == "wmo":
        return str(options.get(CONF_FEED_SOURCE, DEFAULT_WMO_FEED_SOURCE))
    return None


def _endpoints(
    provider: str,
    config: Mapping[str, Any],
    options: Mapping[str, Any],
    *,
    authority_url: str | None = None,
    by_zone_list: bool = False,
) -> list[str]:
    """The upstream URLs this entry's next fetch would use.

    Built from the *resolved* config so a tracker entry names the endpoint it
    is actually polling. NWS and GeoSphere put the location into the URL, and
    there the coordinates are replaced rather than reproduced. ``authority_url`` is the
    WMO authority feed as the provider resolved it, ``None`` before its first
    successful registry read, when the list is the mirror alone.
    ``by_zone_list`` is whether an NWS entry located by a position asks by a
    list of zones and not by the point, which is what local mode does (#316).
    """
    if provider == "nws":
        return _nws_endpoints(config, by_zone_list=by_zone_list)
    if provider == "eccc":
        return [url for _source, url in resolve_feed_urls(options)]
    if provider == "meteoalarm":
        slug = METEOALARM_COUNTRY_SLUGS.get((config.get(CONF_COUNTRY) or "").upper())
        return [METEOALARM_FEED_URL.format(country=slug)] if slug else []
    if provider == "wmo":
        source_id = (config.get(CONF_SOURCE_ID) or "").strip()
        if not source_id:
            return []
        return [url for _feed, url in wmo_feed_urls(options, source_id, authority_url)]
    if provider == "gdacs":
        # Both indexes, always — the union is not configurable.
        return [GDACS_RSS_CURRENT_URL, GDACS_RSS_24H_URL]
    if provider == "bbk":
        ars = (config.get(CONF_ZONE_ID) or "").strip()
        if ars:
            return [BBK_DASHBOARD_URL.format(ars=ars)]
        # GPS scopes union every channel index; the set is not configurable.
        return [BBK_MAPDATA_URL.format(channel=c) for c in BBK_CHANNELS]
    if provider == "au":
        feed = AU_FEEDS.get((config.get(CONF_PROVINCE) or "").strip().upper())
        return [feed[1]] if feed else []
    if provider == "twc":
        region = TWC_REGIONS.get((config.get(CONF_PROVINCE) or "").strip().upper())
        return [TWC_SLOT_URL.format(slot=slot) for slot in region[1]] if region else []
    if provider == "geosphere" and config.get(CONF_GPS_LOC):
        # The point is in the query, as for NWS, so it is replaced.
        return [f"{GEOSPHERE_WARNINGS_URL}?lon={REDACTED}&lat={REDACTED}"]
    return []


# A ``lat,lon`` pair as the providers and ``_resolve_tracker_gps`` write one:
# signed decimals, an optional space after the comma.
_COORDINATE_PAIR = re.compile(r"-?\d{1,3}\.\d+\s*,\s*-?\d{1,3}\.\d+")
# The same position split across query parameters, as GeoSphere's poll URL
# carries it (``lon=16.3738&lat=48.2082``); only the value is replaced.
_COORDINATE_PARAM = re.compile(r"\b(lat|lon)=-?\d{1,3}(?:\.\d+)?")
# The zones of an NWS request, whole: a message can quote an address cut short,
# and the piece of a code at the cut still names a state.
_ZONE_PARAM = re.compile(r"\bzone(?:=|%3D)[^&\s'\"]+", re.IGNORECASE)
# An NWS zone or county code anywhere else (``NYZ072``, ``NYC061``), with the
# rest of a list it begins, the comma plain or percent-encoded.
_ZONE_CODES = re.compile(
    r"[A-Z]{2}[CZ]\d{3}(?!\d)(?:(?:,|%2C)[A-Z0-9]{0,6})*", re.IGNORECASE
)


def _scrub_location(
    text: str | None, config: Mapping[str, Any], *, zones: bool = False
) -> str | None:
    """The last failure message with any coordinates or location entity taken out.

    The providers keep coordinates out of their messages, but the field holds
    whatever the last failure said, and an upstream library's ``str(err)`` can
    quote a request URL. Both the entry's own location values and anything
    shaped like a coordinate pair are replaced, so a message that slips through
    the first layer still cannot carry the user's position into an issue. The
    tracker and country-source entity ids go too: an id often carries a
    person's name (#386).

    ``zones`` is set for an entry that holds a position. An NWS zone code in
    its message then says roughly where that is: in local mode (#316) the
    request is a list of the zones around it, which a library can quote, and
    the service can name the one it refused. An entry configured by zone
    keeps its codes, since the zone is its stated scope.
    """
    if not text:
        return text
    for key in (
        CONF_GPS_LOC,
        CONF_LATITUDE,
        CONF_LONGITUDE,
        CONF_TRACKER_ENTITY,
        CONF_COUNTRY_ENTITY,
    ):
        if value := config.get(key):
            text = text.replace(str(value), REDACTED)
    text = _COORDINATE_PAIR.sub(REDACTED, text)
    text = _COORDINATE_PARAM.sub(lambda m: f"{m.group(1)}={REDACTED}", text)
    if zones:
        text = _ZONE_PARAM.sub(f"zone={REDACTED}", text)
        text = _ZONE_CODES.sub(REDACTED, text)
    return text


def _nws_endpoints(
    config: Mapping[str, Any], *, by_zone_list: bool = False
) -> list[str]:
    """NWS active-alerts and cancellation URLs, with any position redacted.

    In local mode (#316) the question is a list of zones around an offset
    position. It is the position to within the offset, so it is replaced as
    the point is.
    """
    if config.get(CONF_ZONE_ID):
        scope = f"zone={config[CONF_ZONE_ID]}"
    elif config.get(CONF_GPS_LOC):
        scope = f"{'zone' if by_zone_list else 'point'}={REDACTED}"
    else:
        return []
    return [
        f"{NWS_API_BASE}?{scope}",
        f"{NWS_ALL_BASE}?message_type=cancel&{scope}",
    ]


def _local_mode(
    hass: HomeAssistant, state: Mapping[str, Any] | None
) -> dict[str, Any] | None:
    """What an NWS entry in local mode did last, and the dataset it used (#316).

    The provider reports what cannot lead to the place
    (``NWSProvider.local_state``).
    The dataset is named by its checksum and the NWS release it was built
    from, which are the same on every installation.
    """
    if state is None:
        return None
    dataset = async_get_zone_data(hass)
    return {
        **state,
        "zone_dataset": {
            "loaded": dataset.loaded,
            "sha256": dataset.sha256,
            "release_date": dataset.release_date,
        },
    }


def _resolved_changes(
    stored: Mapping[str, Any],
    resolved: Mapping[str, Any],
    key: str,
    *,
    redact: set[str] | frozenset[str] = frozenset(TO_REDACT),
) -> dict[str, Any]:
    """``{key: {changed keys}}``, or nothing at all when resolution changed nothing.

    Redacted on both sides before comparing, so a resolved GPS still registers
    as a change (the stored mapping has no such key) without the value ever
    being reproduced. ``redact`` is the set of keys to redact, ``TO_REDACT``
    unless the caller adds to it.
    """
    before = async_redact_data(dict(stored), redact)
    after = async_redact_data(dict(resolved), redact)
    changed = {k: v for k, v in after.items() if k not in before or before[k] != v}
    return {key: changed} if changed else {}


def _entity_ids(
    hass: HomeAssistant, entry: CAPAlertsConfigEntry, provider: str
) -> dict[str, str]:
    """Alert id → registered ``entity_id`` for this entry's alert entities.

    The rows exist to answer "why is *that* entity still here", and a reporter
    quotes the entity id, not the alert id. Built from the registry rather than
    from live entities so an alert whose entity is disabled or awaiting its
    first write still maps.
    """
    prefix = f"{entry.entry_id}_{provider}_"
    return {
        registered.unique_id.removeprefix(prefix): registered.entity_id
        for registered in er.async_entries_for_config_entry(
            er.async_get(hass), entry.entry_id
        )
        if registered.unique_id.startswith(prefix)
    }


def _alert_row(
    alert: CAPAlert, entity_id: str | None, now: datetime, *, places: bool = True
) -> dict[str, Any]:
    """One alert's identity and lifecycle — no body text, no geometry.

    Sparse, the way ``CAPAlert.to_attributes()`` is: an empty or ``False``
    field is a field the feed said nothing about, and printing twenty of them
    per alert buries the handful that carry the answer.

    ``geocodes`` are kept in full for an entry configured by a zone, a region
    or a country: "my prefix filter matches nothing" is only answerable
    against the codes the feed actually published, and they are no
    finer-grained than what the entry is already configured for. ``places``
    is false for an entry that holds a position, which the download redacts:
    every field named in ``_WITHHELD_FIELDS`` can name the place around it or
    the public alert, so the row is built in full and those fields are taken
    out of it. The row then says whether there is an entity, not which, and
    the times in ``_TIME_FIELDS`` say whether they have passed: that an alert
    is still listed after it expired is what a stuck entity turns on.
    """
    row = {
        "id": alert.id,
        "entity_id": entity_id,
        "identifier": alert.identifier,
        "event": alert.event,
        "sender": alert.sender,
        "msg_type": alert.msg_type,
        "status": alert.status,
        "severity": alert.severity,
        "severity_normalized": alert.severity_normalized,
        "phase": alert.phase,
        "previous_phase": alert.previous_phase,
        "phase_changed": alert.phase_changed,
        "lifecycle_status": alert.lifecycle_status,
        "stale": alert.stale,
        "is_marine": alert.is_marine,
        "sent": alert.sent,
        "onset": alert.onset,
        "expires": alert.expires,
        "ends": alert.ends,
        "has_geometry": bool(alert.geometry_ref),
        "geocodes": {scheme: list(values) for scheme, values in alert.geocodes.items()},
    }
    if not places:
        for name in _WITHHELD_FIELDS:
            del row[name]
        row["has_entity"] = entity_id is not None
        for name in _TIME_FIELDS:
            row[name] = _past_or_ahead(getattr(alert, name), now)
    return _sparse(row)


def _geometry(
    coordinator: Any, entry_id: str, alerts: list[CAPAlert], *, exact: bool = True
) -> dict[str, Any]:
    """The entry's share of the geometry store and what has fallen out of it.

    ``exact`` is false for an entry that holds a position. The size of a
    polygon to the byte can tell which public alert it belongs to, so the
    share is then rounded up to the next hundredth of the budget.
    """
    store = coordinator.geometry_store
    refs, stored_bytes = store.usage(entry_id)
    if not exact:
        step = max(1, store.max_bytes // 100)
        stored_bytes = -(-stored_bytes // step) * step
    return {
        "stored_refs": refs,
        "stored_bytes": stored_bytes,
        "budget_bytes": store.max_bytes,
        "active_without_polygon": sum(
            1 for a in alerts if a.geometry_ref and not store.has(a.geometry_ref)
        ),
    }


def _sparse(row: Mapping[str, Any]) -> dict[str, Any]:
    """Drop the fields a feed said nothing about, keeping ``id`` unconditionally.

    Same rule as ``CAPAlert.to_attributes()``: empty string, ``None``, ``False``
    and empty containers go.
    """
    return {
        key: value
        for key, value in row.items()
        if key == "id" or value not in ("", None, False, {}, [])
    }


def _conventions(
    provider: str, alerts: Sequence[CAPAlert], *, senders: bool = True
) -> dict[str, Any]:
    """The convention rows in effect, and the senders that landed on each.

    The first question a per-sender dialect report raises is which row matched,
    and until now the only way to find out was to reproduce the fetch. Rows are
    keyed by source, so a MeteoAlarm entry relaying both MeteoFrance and a
    default-row member reports two of them. ``senders`` is false for an entry
    that holds a position: a row then counts its senders rather than naming
    them, since a sender can name the place (see ``_POSITION_KEYS``). The key
    stays, and a per-sender key names a national service.
    """
    senders_by_key: dict[str, set[str]] = {}
    for alert in alerts:
        key = _conventions_key(alert.provider, alert.sender)
        senders_by_key.setdefault(key, set()).add(alert.sender)
    rows = [
        {
            "key": key,
            **(
                {"senders": sorted(s for s in names if s)}
                if senders
                else {"sender_count": sum(1 for s in names if s)}
            ),
            **_describe(CONVENTIONS.get(key, SourceConventions())),
        }
        for key, names in sorted(senders_by_key.items())
    ]
    return {
        "provider_row": {
            "key": _conventions_key(provider, ""),
            **_describe(conventions_for(provider)),
        },
        "rows_in_effect": rows,
    }


def _conventions_key(provider: str, sender: str) -> str:
    """The table key ``conventions_for`` would resolve to, spelled out.

    ``conventions_for`` returns the row but not which key produced it, and the
    key is half the answer: "``meteoalarm``, not ``meteoalarm/vigilance@…``"
    is exactly what a MeteoFrance report needs to establish.
    """
    if sender and f"{provider}/{sender}" in CONVENTIONS:
        return f"{provider}/{sender}"
    if provider in CONVENTIONS:
        return provider
    return "(none)"


def _describe(conventions: SourceConventions) -> dict[str, Any]:
    """Render one convention row as JSON.

    Walks the dataclass rather than naming fields, so a rule added to the table
    shows up in the next dump without a change here.
    """
    described: dict[str, Any] = {
        f.name: _render(getattr(conventions, f.name)) for f in fields(conventions)
    }
    described["classifies_marine"] = conventions.classifies_marine
    return described


def _render(value: Any) -> Any:
    """One convention field as JSON — hooks by name, sets sorted, stages by slot."""
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, (frozenset, set)):
        return sorted(value)
    if isinstance(value, tuple):
        return [
            {"slot": stage.slot, "run": _callable_name(stage.run)}
            if isinstance(stage, PipelineStage)
            else _render(stage)
            for stage in value
        ]
    if isinstance(value, Mapping):
        return dict(value)
    if callable(value):
        return _callable_name(value)
    return value


def _callable_name(value: Any) -> str:
    """A hook's name, falling back to its repr for a lambda or a partial."""
    return getattr(value, "__name__", None) or repr(value)
