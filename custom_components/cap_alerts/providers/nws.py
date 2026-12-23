"""NWS GeoJSON API provider — zone/GPS/tracker."""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import fields, replace
from datetime import UTC, datetime, timedelta
from typing import Any

import aiohttp
from yarl import URL

from ..const import CONF_GPS_LOC, CONF_ZONE_ID
from ..conventions import (
    SourceConventions,
    StageContext,
    is_marine_code,
)
from ..model import CAPAlert, geocodes_from
from . import ProviderError, wants_test_messages
from .cap import admits_status
from .cap_content_cache import CAPContentCache
from .nws_conventions import CONVENTIONS as _CONVENTIONS
from .nws_conventions import NWS_MARINE_UGC_PREFIXES as _NWS_MARINE_UGC_PREFIXES
from .nws_conventions import _parse_vtec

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
# the life of the config entry. A zone tracks single-digit concurrent alerts, so
# this is far above any real working set and exists only to bound the pathology.
_MAX_CANCELLABLE_IDS = 256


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
        # Whether the last poll set records aside, so that a run of such polls
        # is reported once and not on every poll.
        self._unreadable = False
        # The size of the page last read, for the ceiling over a whole query.
        self._page_bytes = 0

    @property
    def name(self) -> str:
        return "nws"

    @property
    def conventions(self) -> Mapping[str, SourceConventions]:
        return _CONVENTIONS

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
        url = self._build_url(config)
        if not url:
            return []

        features = await self._features(session, url, user_agent=user_agent)
        read = [_read_record(feature) for feature in features]
        alerts = [alert for alert in read if alert is not None]
        self._set_aside(len(read) - len(alerts))

        # Test and Exercise products go before the re-issue merge and the
        # store's reference matching, so a drill cannot fold into, end, or
        # update a real alert (#438).
        include_tests = wants_test_messages(options)
        alerts = [
            a for a in alerts if admits_status(a.status, include_tests=include_tests)
        ]

        # Runs after pagination completes, never per page: a product and the
        # re-issue superseding it can land on either side of a page boundary.
        ctx = StageContext(now=datetime.now(UTC))
        for run in _NWS_CONVENTIONS.stages_at("merge"):
            alerts = run(alerts, ctx)

        active_ids = {a.id for a in alerts}
        cancellations = await self._fetch_cancellations(
            session, config, active_ids, user_agent=user_agent
        )
        cancellations = [
            c
            for c in cancellations
            if admits_status(c.status, include_tests=include_tests)
        ]
        cancelled_ids = {c.id for c in cancellations}
        now = datetime.now(UTC)
        tracked = {a.id: a.expires for a in alerts}
        # Carry over absent-but-still-cancellable ids, newest first, so the cap
        # sheds the ones that have gone longest without a cancellation.
        carried = 0
        for alert_id, expires in reversed(self._tracked.items()):
            if alert_id in tracked or alert_id in cancelled_ids:
                continue
            if not _still_cancellable(expires, now):
                continue
            if carried >= _MAX_CANCELLABLE_IDS:
                break
            tracked[alert_id] = expires
            carried += 1
        self._tracked = tracked
        return alerts + cancellations

    async def _fetch_cancellations(
        self,
        session: aiohttp.ClientSession,
        config: Mapping[str, Any],
        active_ids: set[str],
        *,
        user_agent: str | None = None,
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
        """
        previously_tracked = self._tracked
        if not previously_tracked:
            return []
        scope = self._build_scope(config)
        if not scope:
            return []

        since = (datetime.now(UTC) - CANCEL_LOOKBACK).strftime("%Y-%m-%dT%H:%M:%SZ")
        url = f"{NWS_ALL_BASE}?message_type=cancel&{scope}&start={since}"
        try:
            data = await self._fetch_page(session, url, user_agent=user_agent)
        except (ProviderError, aiohttp.ClientError, TimeoutError) as err:
            _LOGGER.debug("nws: cancellation lookup failed, retaining alerts: %s", err)
            return []

        found = data.get("features")
        if not isinstance(found, list):
            _LOGGER.debug("nws: cancellation lookup returned no list, retaining alerts")
            return []
        out: list[CAPAlert] = []
        for feature in found:
            alert = _read_record(feature)
            if alert is None:
                # A record that cannot be read ends nothing, and does not
                # stop the cancellations that can be read from ending theirs.
                continue
            if alert.id in previously_tracked and alert.id not in active_ids:
                out.append(alert)
        return out

    def _set_aside(self, unreadable: int) -> None:
        """Report records that could not be read, once per run of such polls."""
        if unreadable and not self._unreadable:
            _LOGGER.warning(
                "nws: %d alert record(s) from NWS could not be read and were set "
                "aside; the alerts that could be read are unaffected",
                unreadable,
            )
        self._unreadable = bool(unreadable)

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
                    # No URL in the message: in GPS and tracker modes it carries
                    # the coordinates, and the message is kept for diagnostics.
                    raise ProviderError(f"NWS API returned {resp.status}")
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
