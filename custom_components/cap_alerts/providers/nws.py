"""NWS GeoJSON API provider — zone/GPS/tracker."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import math
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
from yarl import URL

from ..const import (
    CONF_GPS_LOC,
    CONF_HYSTERESIS_PCT,
    CONF_LOCAL_ZONES,
    CONF_RADIUS_KM,
    CONF_TRACKER_ENTITY,
    CONF_ZONE_ID,
    DEFAULT_HYSTERESIS_PCT,
    DEFAULT_RADIUS_KM,
)
from ..conventions import (
    SourceConventions,
    StageContext,
    is_marine_code,
)
from ..model import CAPAlert, geocodes_from
from . import ProviderError, wants_test_messages
from .cap import admits_status
from .cap_content_cache import CAPContentCache
from .gps import parse_gps
from .nws_conventions import CONVENTIONS as _CONVENTIONS
from .nws_conventions import NWS_MARINE_UGC_PREFIXES as _NWS_MARINE_UGC_PREFIXES
from .nws_conventions import _parse_vtec
from .nws_matching import (
    REQUEST_LIMIT,
    nearby_zones,
    place_alerts,
    request_codes,
    split_codes,
)
from .nws_offset import MIN_HOLD_KM, LockStore, hold_km, offset_range_km
from .nws_zones import ZoneSet

_LOGGER = logging.getLogger(__name__)

NWS_API_BASE = "https://api.weather.gov/alerts/active"
# Cancellations never appear on the active endpoint; they are only reachable
# through the all-messages one. See ``_fetch_cancellations``.
NWS_ALL_BASE = "https://api.weather.gov/alerts"
# Zone lookup, for validating a configured zone before an entry is created.
# Takes a comma-separated ``id`` list and answers with one feature per zone it
# knows, so the whole configured list costs one request.
NWS_ZONES_BASE = "https://api.weather.gov/zones"
# Point lookup, for validating a configured GPS coordinate the same way. 404s
# outside the NWS domain and 200s inside it; coordinates with more than four
# decimal places are answered with a 301 to the rounded form, so callers round
# first. See ``async_validate_config``.
NWS_POINTS_BASE = "https://api.weather.gov/points"
_NWS_HOST = "api.weather.gov"
MAX_PAGINATION_FOLLOWS = 5
# The most one query may hold, over all its pages. The largest single reply
# measured, on 1 December 2026, was 196 alerts in 0.74 MB. Parsed, JSON can
# take more than twenty times its size in memory, so this is kept near what
# is real: a reply past it is not read to its end.
MAX_REPLY_BYTES = 8 * 1024 * 1024
_REPLY_CHUNK = 64 * 1024
# How many times one request may be sent on to another address of the
# service before it is given up.
_MAX_REDIRECTS = 3
_REDIRECTS = frozenset({301, 302, 303, 307, 308})
# How much of a text the service sent is repeated in a failure message.
_QUOTED_CHARS = 200
# What a reply's bytes hold if its text can hold half a character (see
# ``_mended``): the escape for one in either case, the lead byte of one
# written raw, or the zero bytes of a reply in UTF-16 or UTF-32. Looking for
# these is far cheaper than going through the text, and few replies have any.
_HALF_CHARACTER_MARKS = (b"\\ud", b"\\uD", b"\xed", b"\x00")
# The longest whole number, sign included, that is read as one. Anything of
# this length fits in 64 bits.
_LONGEST_WHOLE_NUMBER = 18

# A request naming many zones can fail with HTTP 500 where the same zones in
# two requests succeed: NWS answered one naming 426 and failed on one naming
# 462 (measured 2026-11-20). A list that fails so is asked again in halves,
# down to this length. A shorter list that fails is the service failing, and
# halving it further would only multiply the requests made during an outage.
_SHORTEST_HALVED = 50
# The length that was accepted after a halving is used for this long, and
# then the full length is tried again. The limit is an undocumented failure
# of the service and may move either way; without the memory an entry would
# send one request it knows will fail on every poll, and with no end to it a
# single passing failure would double the entry's requests until a restart.
_HALVING_REMEMBERED = timedelta(hours=24)
# A position with no zone near it is outside the service's coverage, which is
# an ordinary place to be: there are no alerts there, nothing is asked, and
# the poll says so. A traveller gets there with no alert left in range. The
# one case that is not ordinary is a position that leaves coverage in a
# single step while alerts are held, which is what a tracker reporting a
# place it is not at looks like, and also what a flight looks like. It cannot
# be told which. For this long the entry goes on answering for the last
# position it believed, with live data, so that a warning issued there in the
# meantime still arrives; after it, the new position is believed.
_OUT_OF_REACH_HOLD = timedelta(minutes=15)
# A distance already reported for an alert is kept until the new one differs
# by this much. A phone lying still reports a position that wanders by tens
# of metres; without this each wander would rewrite the distance of every
# alert held. Whether an alert applies at the position is never held back.
_DISTANCE_STEP_KM = 0.5
# The widest circle the zone lookup accepts.
_WIDEST_KM = 100_000.0
# The radius has no upper limit. No two places on Earth are farther apart
# than this, so a larger radius reaches nothing more and is read as this one.
_EVERYWHERE_KM = 20_000.0

# What reading a record that is not shaped as an alert can raise.
_UNREADABLE = (
    AttributeError,
    IndexError,
    KeyError,
    OverflowError,
    RecursionError,
    TypeError,
    ValueError,
)

# How far back the cancellation lookup reaches. It only has to cover the gap
# between an alert leaving the active endpoint and the next reconciliation, so
# this is generous rather than tuned; the query is scoped to one zone or point
# and returned single digits over a six-hour national sample.
CANCEL_LOOKBACK = timedelta(hours=6)

# Ceiling on absent alerts still eligible for cancellation discovery. Ids whose
# alert published an expiry age out on their own; one that published none never
# does, so without a cap a source omitting ``expires`` could grow this set for
# the life of the config entry. It exists only to bound that pathology and is far
# above any real working set: a zone tracks single-digit concurrent alerts, and
# an entry in local mode (#316), whatever its radius, no more than the country
# has, which was 758 on a busy day (2026-12-13). It must not be reached by a
# real set: an alert shed here loses its place, and counts as at the position.
_MAX_CANCELLABLE_IDS = 4096


def _carry_over(
    current: dict[str, str], previous: dict[str, str], gone: set[str], now: datetime
) -> dict[str, str]:
    """``current`` plus the IDs of ``previous`` that may still be cancelled.

    Absent-but-still-cancellable IDs are carried newest first, so the cap
    sheds the ones that have gone longest without a cancellation. ``gone``
    are IDs that need no further lookup.
    """
    kept = dict(current)
    carried = 0
    for alert_id, expires in reversed(previous.items()):
        if alert_id in kept or alert_id in gone:
            continue
        if not _still_cancellable(expires, now):
            continue
        if carried >= _MAX_CANCELLABLE_IDS:
            break
        kept[alert_id] = expires
        carried += 1
    return kept


def _still_cancellable(expires: str, now: datetime) -> bool:
    """Whether an absent alert's cancellation is still worth discovering.

    Mirrors ``store._retain_on_absence`` deliberately: eligibility must last
    exactly as long as the store keeps the alert, or the two halves of the
    contract disagree about the same alert. An alert with no parseable
    ``expires`` is retained until an explicit terminal signal arrives, and for
    NWS that signal is a VTEC ``CAN`` product this lookup is the only way to
    see. Dropping such an id would therefore pin the alert live permanently
    while switching off the one mechanism that could ever end it — the worst
    of both policies, and the reason this returns True rather than False for
    an empty or unparseable expiry.

    The store owns the retention decision; this only decides whether to keep
    asking. ``_MAX_CANCELLABLE_IDS`` bounds the resulting set, since ids kept
    on this branch have no timestamp to age them out.
    """
    if not expires:
        return True
    try:
        expires_at = datetime.fromisoformat(expires.replace("Z", "+00:00"))
    except ValueError:
        return True
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=UTC)
    return now < expires_at


# The marine-prefix vocabulary itself lives in the convention table; re-bound
# here so the parse site below reads in NWS terms.
NWS_MARINE_UGC_PREFIXES = _NWS_MARINE_UGC_PREFIXES

_NWS_CONVENTIONS = _CONVENTIONS["nws"]


def _is_marine_nws(codes: tuple[str, ...]) -> bool:
    """Return True if any UGC/zone code is a marine-area code."""
    return is_marine_code(codes, _NWS_CONVENTIONS)


def _compute_alert_id(props: dict[str, Any]) -> str:
    """Compute lifecycle-aware alert ID.

    VTEC-bearing: hash the stable event identity tuple.
    Non-VTEC: hash the alert URL.
    """
    vtec_list = (props.get("parameters") or {}).get("VTEC", [])
    if vtec_list:
        parsed = _parse_vtec(vtec_list[0])
        if parsed:
            # Stable identity: office.phenomena.significance.tracking. No
            # year: VTEC carries it only in the begin time, which NWS rewrites
            # to 000000T0000Z once the event is in progress, so a year in the
            # key changed the id mid-event and left a post-onset CAN unmatched.
            key = (
                f"{parsed['office']}.{parsed['phenomena']}."
                f"{parsed['significance']}.{parsed['tracking']}"
            )
            return hashlib.sha256(key.encode()).hexdigest()[:12]

    # Fallback for non-VTEC alerts
    url = props.get("id", props.get("@id", ""))
    return hashlib.sha256(url.encode()).hexdigest()[:12]


def _extract_zone_codes(uris: list[str]) -> tuple[str, ...]:
    """Extract zone codes from NWS zone URIs, for the marine check only.

    The codes themselves are not published: on the live feed the set is the
    ``UGC`` geocode set on every alert (333 of 333, 2026-10-07), which
    ``geocodes`` already carries.
    """
    codes = []
    for uri in uris:
        # URI like https://api.weather.gov/zones/county/OHC049
        code = uri.rsplit("/", 1)[-1].upper()
        if code:
            codes.append(code)
    return tuple(codes)


def _parameters(props: dict[str, Any]) -> dict[str, Any] | None:
    """The feature's ``parameters`` dict with its ``eventCode`` schemes folded in.

    NWS publishes event codes outside ``parameters``, keyed by scheme
    (``NationalWeatherService``, ``SAME``) with list values like every
    parameter. They land here under those same names, which is where ECCC's
    CAP-CP codes already go, so a consumer reads one slot per provider. The
    feed's own parameters win on a collision; none was found across the
    national active set (``scripts/nws_parameters_probe.py``), this just fixes
    the rule. A new dict, so the feature is never mutated.
    """
    merged: dict[str, Any] = {
        **(props.get("eventCode") or {}),
        **(props.get("parameters") or {}),
    }
    return merged or None


class _StatusError(ProviderError):
    """NWS answered with a status other than 200."""

    def __init__(self, status: int) -> None:
        # No URL in the message: in GPS and tracker modes it carries the
        # coordinates, and the message is kept for diagnostics.
        super().__init__(f"NWS API returned {status}")
        self.status = status


@dataclass(frozen=True, slots=True)
class LocalZones:
    """What the host supplies so that an entry can run in local mode (#316).

    ``zones`` returns the dataset, loading it if need be, and raises
    ``ProviderError`` when there is none to use. It is called on every poll,
    so a dataset replaced on disk is taken up without a restart. ``locks``
    holds the lock records, which every entry in local mode shares, and
    ``owner`` is the name this entry has its record in force under. Keeping
    the records between restarts is the host's business: ``after_lock``,
    when given, is called on the event loop once each poll has its lock
    record, whether or not the poll then succeeds, so that a record just
    made can be written down. ``fixed_points``, when given, is called on the
    event loop on every poll and returns the places the installation has
    configured, the home first, as ``(lat, lon)``; a record is seeded on
    each. ``remember`` is the entry's setting for remembering lock records.
    """

    zones: Callable[[], Awaitable[ZoneSet]]
    locks: LockStore
    after_lock: Callable[[], object] | None = None
    owner: str = ""
    fixed_points: Callable[[], Sequence[tuple[float, float]]] | None = None
    remember: bool = True


@dataclass(frozen=True, slots=True)
class _LocalPoll:
    """One poll's settings in local mode, read and checked."""

    lat: float
    lon: float
    radius_km: float
    hysteresis_pct: float
    min_hold_km: float


@dataclass(frozen=True, slots=True)
class _LocalReply:
    """What one local-mode poll produced."""

    alerts: list[CAPAlert]
    # The zone lists asked about; the cancellation lookup asks the same.
    parts: list[list[str]]
    # IDs of alerts in the replies that lie beyond the radius.
    beyond: set[str]
    # Every alert in the replies, by ID, with its published expiry.
    area: dict[str, str]
    # How far each record returned is from the position, by its CAP identifier,
    # without which a record is not read at all: 0 for one that applies at the
    # position, ``None`` for one that could not be placed. By record and not by
    # alert, since the records of one event share an ID. The segment merge
    # (#463) reads this to take the content from the record written for the
    # position, and ``_placed_km`` to place what the merge made.
    by_message: dict[str, float | None]


def _reported_km(here: bool, distance_km: float | None) -> float | None:
    """The distance reported for one placed record, to a tenth of a kilometre.

    0 only for a record that applies at the position: that is decided by the
    placing, and a record 40 metres outside it is not rounded into it.
    """
    if here:
        return 0.0
    if distance_km is None:
        return None
    return max(round(distance_km, 1), 0.1)


def _nearer(one: float | None, other: float | None) -> float | None:
    """The place of an event published as two records placed differently.

    At the position if either part is. Otherwise unplaced if either part is,
    since that part may be for the position. Otherwise as near as the
    nearer part.
    """
    if one == 0.0 or other == 0.0:
        return 0.0
    if one is None or other is None:
        return None
    return min(one, other)


def _placed_km(alert: CAPAlert, by_message: Mapping[str, float | None]) -> float | None:
    """How far an alert is from the position, by the messages it is made of.

    A merged alert lists those in ``segments``; any other is one message. Read
    after the merge and not before it, because the merge leaves messages out
    that would place the alert wrongly. NWS keeps the message that cancels a
    warning for some zones listed while the warning runs on in others, and an
    entry in a cancelled zone would have it as at the position.
    """
    parts = [part["identifier"] for part in alert.segments]
    places = [by_message.get(part) for part in parts or [alert.identifier]]
    return functools.reduce(_nearer, places)


def _setting(options: Mapping[str, Any], key: str, default: float) -> float:
    """A number from the options, or ``ProviderError`` naming the setting."""
    value = options.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ProviderError(f"NWS local mode: {key} is not a usable number")
    try:
        return float(value)
    except OverflowError:
        # A whole number too long to be a distance or a percentage.
        raise ProviderError(f"NWS local mode: {key} is not a usable number") from None


def _feature_id(feature: Any) -> tuple[str, str] | None:
    """The alert ID a feature would be parsed to and its expiry, if readable."""
    props = feature.get("properties") if isinstance(feature, dict) else None
    if not isinstance(props, dict):
        return None
    try:
        ident = _compute_alert_id(props)
    except _UNREADABLE:
        # A record too damaged to identify. It is one of hundreds for the
        # area, most of them beyond the radius, and must not fail the poll.
        return None
    expires = props.get("expires")
    return ident, expires if isinstance(expires, str) else ""


def _names_an_alert(feature: Any) -> bool:
    """Whether a record is at least an alert: an id and an event, as text.

    A record without them is damage, and the parser would turn it into an
    alert with nothing in it.
    """
    props = feature.get("properties") if isinstance(feature, dict) else None
    if not isinstance(props, dict):
        return False
    ident, event = props.get("id"), props.get("event")
    return (
        isinstance(ident, str)
        and bool(ident.strip())
        and isinstance(event, str)
        and bool(event.strip())
    )


# The fields of an alert that are text. The parser copies them from the
# record as they come.
_TEXT_FIELDS = tuple(
    field.name for field in fields(CAPAlert) if field.type in ("str", "str | None")
)
# Those that are never ``None``. The stages after parsing rely on it.
_ALWAYS_TEXT_FIELDS = tuple(
    field.name for field in fields(CAPAlert) if field.type == "str"
)


def _text_is_text(alert: CAPAlert) -> bool:
    """Whether every text field of a parsed alert holds text, or nothing.

    A record with a list or a number where its event or its sender should
    be parses, and then fails the stages after parsing, which sort and group
    alerts by those fields: one such record would fail the poll. The same
    goes for the lists of text an alert carries: the alerts it refers to,
    which the store looks alerts up by, and its geocodes.
    """
    if not all(
        value is None or isinstance(value, str)
        for value in (getattr(alert, name) for name in _TEXT_FIELDS)
    ):
        return False
    if not all(isinstance(reference, str) for reference in alert.references):
        return False
    return all(
        isinstance(scheme, str) and all(isinstance(code, str) for code in codes)
        for scheme, codes in alert.geocodes.items()
    )


def _is_position(value: Any) -> bool:
    """Whether a value is a longitude and a latitude, as finite numbers."""
    return (
        isinstance(value, list)
        and len(value) >= 2
        and all(
            isinstance(part, (int, float))
            and not isinstance(part, bool)
            and math.isfinite(part)
            for part in value[:2]
        )
    )


def _all(values: Any, test: Callable[[Any], bool]) -> bool:
    return isinstance(values, list) and all(test(value) for value in values)


def _is_ring_list(value: Any) -> bool:
    return _all(value, lambda ring: _all(ring, _is_position))


# How the coordinates of each kind of geometry are laid out.
_GEOMETRY_SHAPES: dict[str, Callable[[Any], bool]] = {
    "Point": _is_position,
    "MultiPoint": lambda value: _all(value, _is_position),
    "LineString": lambda value: _all(value, _is_position),
    "Polygon": _is_ring_list,
    "MultiPolygon": lambda value: _all(value, _is_ring_list),
}


def _usable_geometry(geometry: Any) -> bool:
    """Whether a record's geometry can be handed on as it is.

    The stages after the provider take a geometry's bounds and store it for
    the map. One that is not an object, or whose coordinates are not laid
    out as its type says, would fail there, after the record had been read.
    A kind of geometry not listed is handed on untouched, as before.
    """
    if geometry is None:
        return True
    if not isinstance(geometry, dict) or not isinstance(geometry.get("type"), str):
        return False
    shape = _GEOMETRY_SHAPES.get(geometry["type"])
    coordinates = geometry.get("coordinates")
    if shape is None:
        return coordinates is None or isinstance(coordinates, list)
    return shape(coordinates)


def _read_record(feature: Any) -> CAPAlert | None:
    """One record of a reply as an alert, or ``None`` if it cannot be read.

    A record that is not an alert at all, one the parser cannot take, and
    one with a list or a number where text belongs are each set aside. The
    records around it are read as usual: a reply is many alerts, and one
    that cannot be read says nothing about the others.

    A record that is an alert in every other way but carries a geometry
    that cannot be used is kept, without the geometry: where it applies is
    still told by its zones.
    """
    if not _names_an_alert(feature):
        return None
    try:
        alert = _parse_feature(feature)
    except _UNREADABLE:
        return None
    if not _text_is_text(alert):
        return None
    # A field sent as null is a field left out.
    nulls: dict[str, Any] = {
        name: "" for name in _ALWAYS_TEXT_FIELDS if getattr(alert, name) is None
    }
    if nulls:
        alert = replace(alert, **nulls)
    if not _usable_geometry(alert.geometry):
        alert = replace(alert, geometry=None)
    return alert


def _on_service(address: URL) -> bool:
    """Whether an address is on the service's own host, over https."""
    return (
        address.scheme == "https"
        and address.host == _NWS_HOST
        and address.user is None
        and address.password is None
        and address.explicit_port in (None, 443)
    )


def _next_page(pagination: Any) -> str | None:
    """The address of a reply's next page, or ``None`` when there is none.

    Raises ``ProviderError`` for a next page that is not on the service's
    own host over https: the pages of one reply come from where the first
    one did. The message does not repeat the address.
    """
    following = pagination.get("next") if isinstance(pagination, dict) else None
    if not isinstance(following, str) or not following.strip():
        return None
    try:
        address = URL(following.strip())
        ours = _on_service(address)
    except (TypeError, ValueError):
        ours = False
    if not ours:
        raise ProviderError("NWS API named a next page that is not on its own host")
    # The address as it was read, so that what is asked for is what was checked.
    return str(address)


def _whole_number(digits: str) -> int | float:
    """A whole number as a reply spells it, made a float when it is long.

    Home Assistant cannot write a whole number past 64 bits to a state or a
    response, and Python cannot make one of 310 digits a float. Read as a
    float to begin with, a long one is written without trouble, and one past
    what a float can hold is infinity, which is no part of a position.
    """
    if len(digits) <= _LONGEST_WHOLE_NUMBER:
        return int(digits)
    return float(digits)


def _mended(text: str) -> str:
    """``text`` with U+FFFD in place of each half character.

    JSON can spell one half of a UTF-16 pair on its own (U+D800, say), and
    Python reads it as text. It has no UTF-8 form, so it can be neither
    hashed for an alert's id nor written to an entity's state. An alert with
    one such character is still the alert, and the rest is as it was sent.
    """
    try:
        text.encode()
    except UnicodeEncodeError:
        return text.encode("utf-16", "surrogatepass").decode("utf-16", "replace")
    return text


def _mend_text(data: Any) -> None:
    """Mend every text in a parsed reply, names included, in place.

    Without recursion, so that how deeply a reply is nested does not matter.
    """
    waiting = [data]
    while waiting:
        holder = waiting.pop()
        if isinstance(holder, dict):
            for name in [name for name in holder if _mended(name) != name]:
                holder[_mended(name)] = holder.pop(name)
        places = holder.items() if isinstance(holder, dict) else enumerate(holder)
        for place, value in places:
            if isinstance(value, str):
                holder[place] = _mended(value)
            elif isinstance(value, (dict, list)):
                waiting.append(value)


def _quoted(value: Any) -> str:
    """A text the service sent, cut short, for a failure message."""
    text = value if isinstance(value, str) else type(value).__name__
    if len(text) > _QUOTED_CHARS:
        text = text[:_QUOTED_CHARS] + "…"
    # It goes into a log line and a diagnostics field: nothing in it may
    # start a new line or move the cursor.
    return "".join(ch if ch.isprintable() else "?" for ch in text)


def _parse_feature(feature: dict[str, Any]) -> CAPAlert:
    """Parse a single GeoJSON feature into a CAPAlert."""
    props = feature.get("properties", {})

    # Zone codes, read for marine classification alongside the UGC geocodes.
    zone_codes = _extract_zone_codes(props.get("affectedZones", []))

    # Geocodes — every scheme the feature publishes.
    geocodes = geocodes_from(props.get("geocode") or {})
    geocode_ugc = tuple(geocodes.get("UGC", ()))

    # Headline fallback
    headline = props.get("headline", "")
    if not headline:
        nws_headlines = (props.get("parameters") or {}).get("NWSheadline", [])
        if nws_headlines:
            headline = nws_headlines[0]

    # Geometry — from feature or parsed from properties
    geometry = feature.get("geometry")

    alert_id = _compute_alert_id(props)

    is_marine = _is_marine_nws(geocode_ugc + zone_codes)

    return CAPAlert(
        id=alert_id,
        url=props.get("id", ""),
        identifier=props.get("id", ""),
        event=props.get("event", ""),
        msg_type=props.get("messageType", ""),
        status=props.get("status", ""),
        scope=props.get("scope", ""),
        category=props.get("category", ""),
        urgency=props.get("urgency", ""),
        severity=props.get("severity", ""),
        certainty=props.get("certainty", ""),
        response_type=props.get("response", ""),
        sent=props.get("sent", ""),
        effective=props.get("effective", ""),
        onset=props.get("onset", ""),
        expires=props.get("expires", ""),
        ends=props.get("ends"),
        headline=headline,
        description=props.get("description", ""),
        instruction=props.get("instruction"),
        note=props.get("note", ""),
        web=props.get("web", ""),
        area_desc=props.get("areaDesc", ""),
        geocodes=geocodes,
        geometry=geometry,
        sender=props.get("sender", ""),
        sender_name=props.get("senderName", ""),
        references=tuple(
            ref["identifier"] if isinstance(ref, dict) else str(ref)
            for ref in (props.get("references", []) or [])
        ),
        parameters=_parameters(props),
        provider="nws",
        is_marine=is_marine,
    )


class NWSProvider:
    """NWS GeoJSON API provider."""

    def __init__(self) -> None:
        # Ids eligible for cancellation discovery, mapped to their published
        # ``expires``. The coordinator holds one provider instance for the life
        # of the config entry, so this survives between reconciliations and
        # scopes the cancellation lookup to alerts this entry was actually
        # tracking. An id stays eligible after leaving the active set for as
        # long as its expiry has not passed — the store retains the alert for
        # exactly that window, so a lookup that fails in the cycle an alert
        # vanishes can still discover its cancellation on a later cycle instead
        # of forgetting the id and holding the alert to expiry. Dropping the id
        # once its expiry passes mirrors the store, which has terminated the
        # alert by then: emitting a late cancellation past that point would
        # fire a second, unpaired ``incident_removed``.
        self._tracked: dict[str, str] = {}
        # Set by the host when the entry may run in local mode (#316). The
        # option turns the mode on; without this there is nothing to run it
        # with, and the fetch fails rather than send the coordinates.
        self.local: LocalZones | None = None
        # Local mode only: every alert the last replies held for the area
        # asked about, placed here or not, with its expiry. Whether the
        # cancellation lookup is made is decided from this and never from
        # ``_tracked``: which alerts lie within the radius depends on the
        # position, and a request made only when one does would tell NWS so.
        self._area: dict[str, str] = {}
        # Local mode only: the longest zone list one request may name, and
        # when a shorter one learned from a halving stops applying.
        self._limit = REQUEST_LIMIT
        self._limit_until: datetime | None = None
        # Whether the last poll set records aside, so that a run of such polls
        # is reported once and not on every poll.
        self._unreadable = False
        # The size of the page last read, for the ceiling over a whole query.
        self._page_bytes = 0
        # Local mode only: how many alerts the last poll returned, and when
        # the position was first found out of reach of every zone.
        self._in_range = 0
        self._left_at: datetime | None = None
        # Local mode only: the last position found within coverage. Kept in
        # memory and nowhere else.
        self._believed: tuple[float, float] | None = None
        # Local mode only, for the entities: how far each alert the entry
        # holds is from the position, in kilometres, by alert ID. 0 for an
        # alert that applies at the position; ``None`` for one that could not
        # be placed, which may be for the position. ``None`` as a whole when
        # the entry is not in local mode or has not polled yet. Worked out
        # here from the position; it is never sent anywhere.
        self.placement: dict[str, float | None] | None = None
        # Local mode only, for the diagnostics download: what the last poll
        # did, as counts and a word for where the position stood. Never a
        # position, a zone code or anything of a lock record.
        self._last_poll: dict[str, Any] = {
            "position": "not_polled",
            "zone_lists": 0,
            "unreadable_records": 0,
        }

    @property
    def name(self) -> str:
        return "nws"

    @property
    def conventions(self) -> Mapping[str, SourceConventions]:
        return _CONVENTIONS

    def export_state(self) -> dict[str, Any]:
        """Where each alert was placed, for the restore file (``RestorableProvider``).

        An alert that leaves the replies while Home Assistant is down is held
        until it expires, as one that leaves them while it runs is. Without
        this the place of the first would be lost, and it would count as at
        the position for as long as it is held. Empty outside local mode.
        """
        if not self.placement:
            return {}
        return {
            "placed": {
                alert_id: {"km": km, "expires": self._tracked.get(alert_id, "")}
                for alert_id, km in self.placement.items()
            }
        }

    def restore_state(self, state: Mapping[str, Any]) -> None:
        """Take the places back, in local mode only. What cannot be read is dropped.

        The alerts are tracked again too, which is what a place is kept by. So
        one that was cancelled while Home Assistant was down is found to be.
        """
        placed = state.get("placed")
        if self.local is None or not isinstance(placed, Mapping):
            return
        placement: dict[str, float | None] = {}
        for alert_id, saved in placed.items():
            if not isinstance(saved, Mapping):
                continue
            km, expires = saved.get("km"), saved.get("expires")
            if not isinstance(expires, str):
                continue
            if km is not None and (
                isinstance(km, bool)
                or not isinstance(km, (int, float))
                or not 0 <= km <= _EVERYWHERE_KM
            ):
                continue
            placement[alert_id] = km
            self._tracked[alert_id] = expires
        self.placement = placement or None

    @property
    def places_alerts(self) -> bool:
        """Whether this entry's alerts are placed against its position (#316).

        For the entity platform, with ``placement``, so that an entry whose
        provider places alerts can be given a count of nearby alerts and a
        count of all within the radius beside the count at the position, and
        a distance on every alert, without the platform knowing which
        provider this is.
        """
        return self.local is not None

    @property
    def local_state(self) -> dict[str, Any] | None:
        """Local mode's facts for the diagnostics download (#316).

        ``None`` for an entry not in local mode. A diagnostics file is
        pasted into public issues, so this holds one word for where the
        position stood, small counts and yes or no, and nothing a place could
        be worked out from: no position, no zone code, no lock record, no
        distance. The distances together would fix the position to a few
        hundred metres. How many alerts the area asked about has is not in it
        either: active alerts are public, so the number narrows where that
        area is.
        """
        local = self.local
        if local is None:
            return None
        placed: dict[str, bool] | None = None
        if self.placement is not None:
            values = self.placement.values()
            placed = {
                "at_position": any(value == 0 for value in values),
                "nearby": any(value for value in values),
                "unplaced": any(value is None for value in values),
            }
        return {
            **self._last_poll,
            # Whether NWS refused a list and shorter ones are in use. Not the
            # length: it is half that of the list refused, and so says how
            # many zones were asked about.
            "lists_shortened": self._limit < REQUEST_LIMIT,
            "alerts_in_area_asked": bool(self._area),
            "alerts_placed": placed,
            "lock_records": len(local.locks),
        }

    async def async_validate_config(
        self,
        session: aiohttp.ClientSession,
        config: Mapping[str, Any],
        *,
        user_agent: str | None = None,
    ) -> str | None:
        """Check that the configured zone or point is one NWS serves.

        Zone mode: one request covers the whole list — ``/zones?id=A,B``
        returns a feature per zone it knows — and a well-formed zone that
        simply does not exist comes back as an empty collection, which is the
        case ``_validate_zone`` cannot catch: ``OHZ999`` matches the pattern
        and does not exist.

        GPS mode: ``/points/{lat},{lon}`` 404s outside the NWS domain and 200s
        inside it, territories included (issue #160). The domain coincides
        with the one ``alerts?point=`` enforces — everywhere ``/points/``
        404s, the alerts endpoint answers 400 "out of bounds" — so a point
        rejected here is one that would fail every poll, and a point that
        passes will be accepted by the poll URL. Probed over water too: US
        marine zones answer 200 (near-shore, Great Lakes, offshore 60–80 nm),
        so the 404 rejects nothing a boater can use. Coordinates are rounded
        to four decimal places because the endpoint 301s higher precision to
        the rounded form, and ``_build_scope`` polls at that precision anyway.

        Tracker mode stays unvalidated: a tracker is supposed to move.
        """
        headers = {"Accept": "application/geo+json"}
        if user_agent:
            headers["User-Agent"] = user_agent

        zones = str(config.get(CONF_ZONE_ID, "") or "").strip()
        if zones:
            async with session.get(
                f"{NWS_ZONES_BASE}?id={zones}", headers=headers
            ) as resp:
                if resp.status != 200:
                    # The shape is already guaranteed by ``_validate_zone``, so
                    # a non-200 here is the service, not the input.
                    return "cannot_connect"
                data = await resp.json()
            published = {
                (feature.get("properties") or {}).get("id")
                for feature in data.get("features", [])
            }
            wanted = [z.strip() for z in zones.split(",") if z.strip()]
            return "unknown_zone" if any(z not in published for z in wanted) else None

        gps = str(config.get(CONF_GPS_LOC, "") or "").strip()
        if not gps:
            return None
        try:
            parts = gps.split(",")
            lat = round(float(parts[0].strip()), 4)
            lon = round(float(parts[1].strip()), 4)
        except (ValueError, IndexError):
            # Shape is ``_validate_gps``'s job; nothing authoritative to ask.
            return None
        async with session.get(
            f"{NWS_POINTS_BASE}/{lat},{lon}", headers=headers
        ) as resp:
            if resp.status == 404:
                # The one answer that speaks to the input: NWS does not serve
                # this point, and the poll URL would 400 on it every cycle.
                return "point_not_served"
            if resp.status != 200:
                return "cannot_connect"
        return None

    async def async_fetch(
        self,
        session: aiohttp.ClientSession,
        config: Mapping[str, Any],
        options: Mapping[str, Any],
        *,
        cap_content_cache: CAPContentCache | None = None,
        user_agent: str | None = None,
    ) -> list[CAPAlert]:
        """Fetch active alerts from NWS."""
        poll = self._local_poll(config, options)
        local: _LocalReply | None = None
        if poll is None:
            url = self._build_url(config)
            if not url:
                return []
            features = await self._features(session, url, user_agent=user_agent)
            read = [_read_record(feature) for feature in features]
            alerts = [alert for alert in read if alert is not None]
            self._set_aside(len(read) - len(alerts))
        else:
            local = await self._fetch_local(session, poll, user_agent=user_agent)
            alerts = local.alerts

        # Test and Exercise products go before the re-issue merge and the
        # store's reference matching, so a drill cannot fold into, end, or
        # update a real alert (#438).
        include_tests = wants_test_messages(options)
        alerts = [
            a for a in alerts if admits_status(a.status, include_tests=include_tests)
        ]

        # Runs after pagination completes, never per page: a product and the
        # re-issue superseding it can land on either side of a page boundary.
        # In local mode the segments of one event come back for every zone in
        # reach, and the merge takes the content from the one nearest the
        # position (#463). Where the service matched, it is left to choose.
        ctx = StageContext(
            now=datetime.now(UTC),
            distances_km=local.by_message if local is not None else None,
        )
        for run in _NWS_CONVENTIONS.stages_at("merge"):
            alerts = run(alerts, ctx)

        # In local mode an alert beyond the radius is still running. A
        # cancellation that names it (NWS cancels a warning over part of its
        # area) ends nothing here, and it does not stay eligible for one
        # either: it left the set because the position moved away from it,
        # and the store has dropped it by then.
        beyond = local.beyond if local is not None else set()
        if local is not None:
            self._in_range = len(alerts)
        active_ids = {a.id for a in alerts}
        cancellations = await self._fetch_cancellations(
            session,
            config,
            active_ids | beyond,
            user_agent=user_agent,
            parts=local.parts if local is not None else None,
        )
        cancellations = [
            c
            for c in cancellations
            if admits_status(c.status, include_tests=include_tests)
        ]
        cancelled_ids = {c.id for c in cancellations}
        now = datetime.now(UTC)
        self._tracked = _carry_over(
            {a.id: a.expires for a in alerts},
            self._tracked,
            cancelled_ids | beyond,
            now,
        )
        self._area = (
            _carry_over(local.area, self._area, set(), now) if local is not None else {}
        )
        if local is None:
            self.placement = None
        else:
            # An alert absent from this poll that the store may still hold
            # keeps the place it last had.
            last = self.placement or {}
            placement = {
                alert_id: last[alert_id]
                for alert_id in self._tracked
                if alert_id in last
            }
            for alert in alerts:
                distance = _placed_km(alert, local.by_message)
                before = last.get(alert.id)
                if distance and before and abs(distance - before) < _DISTANCE_STEP_KM:
                    distance = before
                placement[alert.id] = distance
            self.placement = placement
        return alerts + cancellations

    async def _fetch_cancellations(
        self,
        session: aiohttp.ClientSession,
        config: Mapping[str, Any],
        active_ids: set[str],
        *,
        user_agent: str | None = None,
        parts: list[list[str]] | None = None,
    ) -> list[CAPAlert]:
        """Cancellations for alerts this provider returned last time.

        NWS publishes cancellations as first-class products carrying VTEC action
        ``CAN`` and ``messageType=Cancel``, but **never on the active endpoint**:
        measured over a six-hour national window, 101 of 101 cancellations were
        absent from ``/alerts/active``. Polling only that endpoint therefore
        makes a genuine cancellation indistinguishable from a dropped record,
        which is what forces the store's retain-on-absence rule to hold a
        cancelled warning until its published expiry. Fetching them restores the
        explicit signal, so a cancelled alert terminates in the cycle it was
        cancelled rather than at expiry, and does so with a provider-declared
        reason rather than an inference.

        Two filters keep this from manufacturing events. Cancellations are
        emitted only for ids this provider previously returned that are still
        within their published expiry (``_tracked``), because a
        terminal alert the store has never seen fires ``incident_removed`` with
        no matching creation — which is correct for a feed that can deliver an
        already-ended alert, and wrong here, where the window would otherwise
        produce removals for alerts filtered out as marine or issued before this
        entry existed. And an id still in the active set is skipped: NWS can
        cancel a warning over part of its area while it runs on elsewhere (1 of
        174 terminal products in the sample), and there the active record is the
        truthful one.

        A failure here is not a poll failure. Losing the confirmation means an
        alert lingers to its expiry, which is the behavior without this fetch at
        all, so the error is swallowed rather than failing an otherwise good
        update. The id stays eligible (see ``_tracked``), so the next cycle's
        lookup retries the discovery rather than forgetting the alert.

        ``parts`` is given in local mode: the zone lists the active alerts
        were asked about. The lookup asks about the same zones, so it sends
        no more of the position than the poll did.
        """
        previously_tracked = self._tracked
        # In local mode the lookup is made whenever the area asked about has
        # had an alert, whether or not one was within the radius (``_area``).
        if not (previously_tracked if parts is None else self._area):
            return []
        since = (datetime.now(UTC) - CANCEL_LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ")
        features: list[Any]
        try:
            if parts is None:
                scope = self._build_scope(config)
                if not scope:
                    return []
                url = f"{NWS_ALL_BASE}?message_type=cancel&{scope}&start={since}"
                data = await self._fetch_page(session, url, user_agent=user_agent)
                found = data.get("features")
                if not isinstance(found, list):
                    raise ProviderError("NWS API returned no list of alerts")
                features = found
            else:
                features = await self._zone_features(
                    session,
                    f"{NWS_ALL_BASE}?message_type=cancel&start={since}&zone=",
                    parts,
                    user_agent=user_agent,
                    follow=False,
                )
        except (ProviderError, aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("nws: cancellation lookup failed, retaining alerts: %s", err)
            return []

        out: list[CAPAlert] = []
        for feature in features:
            alert = _read_record(feature)
            if alert is None:
                # A record that cannot be read ends nothing, and does not
                # stop the cancellations that can be read from ending theirs.
                continue
            if alert.id in previously_tracked and alert.id not in active_ids:
                out.append(alert)
        return out

    def _local_poll(
        self, config: Mapping[str, Any], options: Mapping[str, Any]
    ) -> _LocalPoll | None:
        """This poll's settings when the entry runs in local mode, else ``None``.

        Local mode is for an entry located by coordinates, fixed or a
        tracker's; an entry configured by zone already asks by zone. A fixed
        location does not move, so it has no hysteresis; every entry has the
        minimum hold, which is how far it reaches for a record.

        No message here carries the position or a setting's value: it is kept
        as the entry's last failure and lands in diagnostics.
        """
        if not options.get(CONF_LOCAL_ZONES):
            return None
        if config.get(CONF_ZONE_ID) or not config.get(CONF_GPS_LOC):
            return None
        position = parse_gps(str(config[CONF_GPS_LOC]))
        if position is None:
            raise ProviderError("NWS local mode: the position could not be read")
        tracker = CONF_TRACKER_ENTITY in config
        return _LocalPoll(
            lat=position[0],
            lon=position[1],
            radius_km=min(
                _setting(options, CONF_RADIUS_KM, DEFAULT_RADIUS_KM), _EVERYWHERE_KM
            ),
            hysteresis_pct=(
                _setting(options, CONF_HYSTERESIS_PCT, DEFAULT_HYSTERESIS_PCT)
                if tracker
                else 0.0
            ),
            # A fixed location too: it has to reach the record seeded on
            # the home, which is rarely the same point to the metre.
            min_hold_km=MIN_HOLD_KM,
        )

    async def _fetch_local(
        self,
        session: aiohttp.ClientSession,
        poll: _LocalPoll,
        *,
        user_agent: str | None = None,
    ) -> _LocalReply:
        """The alerts within the radius, without sending the position (#316).

        The request is calculated from the lock record's apparent centre and
        the largest offset it could have, never from the position; the replies
        are then placed against the position here. The zone lookups run in
        the executor: at a wide radius they take longer than the event loop
        should wait.

        Fails when there is no dataset. It never falls back to ``point=``:
        that would send the coordinates the mode exists to keep back.
        """
        local = self.local
        if local is None:
            raise ProviderError("NWS local mode: no zone data has been supplied")
        zones = await local.zones()
        locks = local.locks
        now = datetime.now(UTC)
        today = now.toordinal()
        # Read here, on the event loop: the host looks at Home Assistant's
        # own state for them. A host that fails to supply them stops nothing.
        fixed_points: Sequence[tuple[float, float]] = ()
        if local.fixed_points is not None:
            try:
                fixed_points = list(local.fixed_points())
            except Exception:
                _LOGGER.debug("nws: the fixed points could not be read", exc_info=True)
        if self._limit_until is not None and now >= self._limit_until:
            self._limit, self._limit_until = REQUEST_LIMIT, None
        limit = self._limit

        loop = asyncio.get_running_loop()
        nothing = _LocalReply(alerts=[], parts=[], beyond=set(), area={}, by_message={})
        unusable = "NWS local mode: the position, radius or hysteresis is not usable"

        def covered() -> bool:
            # Whether any zone is near enough that a request for this
            # position could name it, wherever its offset fell: the radius,
            # the hold, and the largest offset twice over. Worked out here
            # from the position, and nothing of it is sent.
            _smallest, largest = offset_range_km(poll.radius_km)
            hold = max(hold_km(poll.radius_km, poll.hysteresis_pct), poll.min_hold_km)
            widest = min(poll.radius_km + 2 * largest + hold, _WIDEST_KM)
            return bool(nearby_zones(zones, poll.lat, poll.lon, widest))

        try:
            in_coverage = await loop.run_in_executor(None, covered)
        except ValueError:
            # The reason names the value refused, which may be the position.
            raise ProviderError(unusable) from None
        if in_coverage:
            self._left_at = None
            self._believed = (poll.lat, poll.lon)
        else:
            if self._left_at is None:
                self._left_at = now
            if (
                not self._in_range
                or self._believed is None
                or now - self._left_at >= _OUT_OF_REACH_HOLD
            ):
                # Out of coverage, with nothing held or for long enough to
                # be believed. No lock record is made for such a position.
                self._polled("out_of_coverage", [])
                return nothing
            # See ``_OUT_OF_REACH_HOLD``: answer for the last believed
            # position. What is asked is what was asked before the step.
            poll = replace(poll, lat=self._believed[0], lon=self._believed[1])
        position = poll
        stood = "in_coverage" if in_coverage else "held_at_last_believed"

        def calculate() -> list[list[str]]:
            locks.claim(
                local.owner, radius_km=position.radius_km, remember=local.remember
            )
            locks.seed(fixed_points, today=today)
            lock = locks.lock_for(
                position.lat,
                position.lon,
                radius_km=position.radius_km,
                hysteresis_pct=position.hysteresis_pct,
                today=today,
                min_hold_km=position.min_hold_km,
                owner=local.owner,
            )
            codes = request_codes(
                zones, *lock.centre, lock.request_radius_km(position.radius_km)
            )
            return split_codes(codes, limit)

        try:
            parts = await loop.run_in_executor(None, calculate)
        except ValueError:
            raise ProviderError(unusable) from None
        if local.after_lock is not None:
            local.after_lock()
        self._polled(stood, parts)
        if not parts:
            # Zones are near, and none is within reach of the centre drawn.
            return nothing

        features = await self._zone_features(
            session, f"{NWS_API_BASE}?zone=", parts, user_agent=user_agent
        )
        try:
            placed = await loop.run_in_executor(
                None,
                place_alerts,
                zones,
                features,
                poll.lat,
                poll.lon,
                poll.radius_km,
            )
        except ValueError:
            raise ProviderError(
                "NWS local mode: the alerts could not be placed"
            ) from None
        # One of these records failing to parse must not fail the poll: the
        # reply covers the whole area asked about, and a record that cannot
        # be placed at all is kept by ``place_alerts`` as possibly here.
        alerts = []
        by_message: dict[str, float | None] = {}
        unreadable = 0
        for where in placed:
            alert = _read_record(where.feature)
            if alert is None:
                unreadable += 1
                continue
            alerts.append(alert)
            by_message[alert.identifier] = _reported_km(where.here, where.distance_km)
        self._set_aside(unreadable)
        self._last_poll["unreadable_records"] = unreadable
        area = dict(found for found in map(_feature_id, features) if found)
        return _LocalReply(
            alerts=alerts,
            parts=parts,
            beyond=set(area) - {alert.id for alert in alerts},
            area=area,
            by_message=by_message,
        )

    def _set_aside(self, unreadable: int) -> None:
        """Report records that could not be read, once per run of such polls."""
        if unreadable and not self._unreadable:
            _LOGGER.warning(
                "nws: %d alert record(s) from NWS could not be read and were set "
                "aside; the alerts that could be read are unaffected",
                unreadable,
            )
        self._unreadable = bool(unreadable)

    def _polled(self, stood: str, parts: list[list[str]]) -> None:
        """Record what this poll asked, for ``local_state``.

        The number of lists and not the number of zones: with the dataset,
        which is public, a zone count narrows where the request was centred.
        """
        self._last_poll = {
            "position": stood,
            "zone_lists": len(parts),
            "unreadable_records": 0,
        }

    async def _zone_features(
        self,
        session: aiohttp.ClientSession,
        prefix: str,
        parts: list[list[str]],
        *,
        user_agent: str | None = None,
        follow: bool = True,
    ) -> list[Any]:
        """The features for several zone lists, each alert once.

        One request per list, one after another. An alert whose zones fall in
        two lists comes back in both replies and is kept once, by its ID.

        ``follow`` is whether further pages are asked for. The cancellation
        lookup passes ``False``, as the lookup by point or zone has always
        read one page: ``alerts`` gives a link to a next page with every
        reply that holds anything, and that page was empty each of the six
        times it was followed (measured 2026-11-24, up to 36 cancellations
        for 273 zones). A page holds 500.
        """
        merged: list[Any] = []
        seen: set[str] = set()
        for part in parts:
            for feature in await self._part_features(
                session, prefix, part, user_agent=user_agent, follow=follow
            ):
                props = feature.get("properties") if isinstance(feature, dict) else None
                ident = props.get("id") if isinstance(props, dict) else None
                if isinstance(ident, str) and ident:
                    if ident in seen:
                        continue
                    seen.add(ident)
                merged.append(feature)
        return merged

    async def _part_features(
        self,
        session: aiohttp.ClientSession,
        prefix: str,
        codes: list[str],
        *,
        user_agent: str | None = None,
        follow: bool = True,
    ) -> list[Any]:
        """The features for one zone list, asked in halves if it fails as too long."""
        if not codes:
            return []
        url = prefix + ",".join(codes)
        try:
            if follow:
                return await self._features(session, url, user_agent=user_agent)
            data = await self._fetch_page(session, url, user_agent=user_agent)
            found = data.get("features")
            if not isinstance(found, list):
                raise ProviderError("NWS API returned no list of alerts")
            return found
        except _StatusError as err:
            if err.status != 500 or len(codes) <= _SHORTEST_HALVED:
                raise
        _LOGGER.debug(
            "nws: a request naming %d zones failed with HTTP 500; asking in halves",
            len(codes),
        )
        middle = -(-len(codes) // 2)
        first = await self._part_features(
            session, prefix, codes[:middle], user_agent=user_agent, follow=follow
        )
        second = await self._part_features(
            session, prefix, codes[middle:], user_agent=user_agent, follow=follow
        )
        # Both halves were answered, so the length was the cause. A halving
        # inside this one has already set a shorter length; keep that.
        if middle < self._limit:
            self._limit = middle
            self._limit_until = datetime.now(UTC) + _HALVING_REMEMBERED
        return first + second

    async def _features(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        user_agent: str | None = None,
    ) -> list[Any]:
        """Every record of one query, following its pagination."""
        features: list[Any] = []
        follows = 0
        received = 0
        next_url: str | None = url
        while next_url and follows <= MAX_PAGINATION_FOLLOWS:
            self._page_bytes = 0
            data = await self._fetch_page(session, next_url, user_agent=user_agent)
            received += self._page_bytes
            if received > MAX_REPLY_BYTES:
                raise ProviderError(
                    f"NWS API reply is larger than {MAX_REPLY_BYTES} bytes"
                )
            # A reply with no list at all is not a reply with an empty one.
            found = data.get("features")
            if not isinstance(found, list):
                # Reported, not read as "no alerts": the store would take
                # their absence for their end.
                raise ProviderError("NWS API returned no list of alerts")
            features.extend(found)
            next_url = _next_page(data.get("pagination"))
            follows += 1
        return features

    def _build_url(self, config: Mapping[str, Any]) -> str:
        """Build the NWS active-alerts URL from config."""
        scope = self._build_scope(config)
        return f"{NWS_API_BASE}?{scope}" if scope else ""

    def _build_scope(self, config: Mapping[str, Any]) -> str:
        """The location query fragment, shared by the active and cancel URLs."""
        if config.get(CONF_ZONE_ID):
            zone_id = config[CONF_ZONE_ID]
            return f"zone={zone_id}"

        if config.get(CONF_GPS_LOC):
            gps = config[CONF_GPS_LOC]
            # Round to 4 decimal places for CDN cache hits
            try:
                parts = gps.split(",")
                lat = round(float(parts[0].strip()), 4)
                lon = round(float(parts[1].strip()), 4)
                return f"point={lat},{lon}"
            except (ValueError, IndexError):
                return ""

        return ""

    async def _fetch_page(
        self,
        session: aiohttp.ClientSession,
        url: str,
        *,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        """Fetch a single page from NWS API."""
        headers = {"Accept": "application/geo+json"}
        if user_agent:
            headers["User-Agent"] = user_agent
        body = bytearray()
        address = URL(url)
        for _hop in range(_MAX_REDIRECTS + 1):
            # Redirects are followed here, one at a time, and only to the
            # service's own host: a request sent on stays where it was sent.
            async with session.get(
                address, headers=headers, allow_redirects=False
            ) as resp:
                if resp.status in _REDIRECTS:
                    where = resp.headers.get("Location", "")
                    try:
                        ours = bool(where.strip())
                        address = address.join(URL(where.strip()))
                        ours = ours and _on_service(address)
                    except (TypeError, ValueError):
                        ours = False
                    if not ours:
                        raise ProviderError(
                            "NWS API redirected to an address not on its own host"
                        )
                    continue
                if resp.status != 200:
                    raise _StatusError(resp.status)
                # Read in pieces and stopped at the ceiling, whatever length
                # was announced, so the size of a reply is settled before it
                # is held whole and parsed.
                async for chunk in resp.content.iter_chunked(_REPLY_CHUNK):
                    body += chunk
                    if len(body) > MAX_REPLY_BYTES:
                        raise ProviderError(
                            f"NWS API reply is larger than {MAX_REPLY_BYTES} bytes"
                        )
                break
        else:
            raise ProviderError("NWS API redirected too many times")
        self._page_bytes = len(body)
        try:
            data: Any = json.loads(body, parse_int=_whole_number)
        except (ValueError, RecursionError) as err:
            # A truncated or non-JSON body. Raised as ProviderError so the
            # cancellation lookup's best-effort handler and the coordinator
            # both see a provider failure rather than an unexpected error.
            raise ProviderError(
                f"NWS API returned malformed JSON: {type(err).__name__}"
            ) from err

        if not isinstance(data, dict):
            raise ProviderError("NWS API returned JSON that is not an object")
        if any(mark in body for mark in _HALF_CHARACTER_MARKS):
            _mend_text(data)
        # NWS sometimes returns error objects with 200 status
        if data.get("type") != "FeatureCollection":
            problem_type = _quoted(data.get("type", "unknown"))
            detail = _quoted(data.get("detail", ""))
            raise ProviderError(f"NWS API returned {problem_type}: {detail}")

        return data
