"""NWS conventions: marine UGC prefixes, VTEC severity, the re-issue collapse.

One source's interpretive rules, exposed to the provider as ``CONVENTIONS``.

Everything NWS-shaped the rules need is read back out of ``CAPAlert.parameters``
rather than from typed fields: the model carries CAP plus normalization
metadata and nothing from one provider's envelope (issue #292). The provider
copies the GeoJSON ``parameters`` dict through verbatim, so ``VTEC`` is there
under NWS's own name; ``_parse_vtec`` lives here because both the severity hook
and the re-issue key need it and the provider module imports this one.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from datetime import timedelta
from types import MappingProxyType
from typing import Any

from ..conventions import (
    PipelineStage,
    SourceConventions,
    StageContext,
    episode_id,
    parse_instant,
)
from ..model import CAPAlert, geocodes_from

# --- icons ------------------------------------------------------------------

# NWS event-name (CAP ``event``) → mdi. Keys are case-insensitive matched.
_NWS_EVENT_ICONS: dict[str, str] = {
    "tornado warning": "mdi:weather-tornado",
    "tornado watch": "mdi:weather-tornado",
    "severe thunderstorm warning": "mdi:weather-lightning",
    "severe thunderstorm watch": "mdi:weather-lightning",
    "flood warning": "mdi:home-flood",
    "flood watch": "mdi:home-flood",
    "flash flood warning": "mdi:water",
    "flash flood watch": "mdi:water",
    "coastal flood warning": "mdi:waves",
    "coastal flood watch": "mdi:waves",
    "winter storm warning": "mdi:snowflake-alert",
    "winter storm watch": "mdi:snowflake-alert",
    "winter weather advisory": "mdi:snowflake",
    "blizzard warning": "mdi:snowflake-alert",
    "ice storm warning": "mdi:snowflake-melt",
    "excessive heat warning": "mdi:weather-sunny-alert",
    "excessive heat watch": "mdi:weather-sunny-alert",
    "heat advisory": "mdi:weather-sunny-alert",
    "red flag warning": "mdi:fire",
    "fire weather watch": "mdi:fire",
    "high wind warning": "mdi:weather-windy",
    "high wind watch": "mdi:weather-windy",
    "wind advisory": "mdi:weather-windy",
    "dense fog advisory": "mdi:weather-fog",
    "air quality alert": "mdi:smog",
    "special weather statement": "mdi:alert-circle",
    "hurricane warning": "mdi:weather-hurricane",
    "hurricane watch": "mdi:weather-hurricane",
    "tropical storm warning": "mdi:weather-hurricane",
    "tropical storm watch": "mdi:weather-hurricane",
    "tsunami warning": "mdi:tsunami",
    "tsunami watch": "mdi:tsunami",
}


def nws_icon(alert: CAPAlert, event: str) -> str | None:
    """Exact match on the NWS event name; None lets the shared sweep run."""
    return _NWS_EVENT_ICONS.get(event)


# --- severity ---------------------------------------------------------------

# UGC area prefixes (first two chars of a zone code) that denote marine/water
# zones — coastal/offshore waters, Great Lakes, and high-seas areas. These are
# disjoint from the US state/territory postal codes used for land zones, so a
# prefix test never misclassifies a land alert. A newly minted marine-area code
# would need to be added here; until then such an alert classifies as land
# (fail-open — a marine alert is shown, never a non-marine alert hidden).
NWS_MARINE_UGC_PREFIXES: frozenset[str] = frozenset(
    {
        "AM",  # Western North Atlantic / Caribbean / Gulf offshore
        "AN",  # Atlantic coastal/offshore
        "GM",  # Gulf of Mexico
        "LC",  # Lake St. Clair
        "LE",  # Lake Erie
        "LH",  # Lake Huron
        "LM",  # Lake Michigan
        "LO",  # Lake Ontario
        "LS",  # Lake Superior
        "PH",  # Hawaiian coastal/offshore
        "PK",  # Alaskan coastal
        "PM",  # Western Pacific (Marianas)
        "PS",  # American Samoa
        "PZ",  # Pacific coastal/offshore
        "SL",  # St. Lawrence River
    }
)

# VTEC regex: /P.ACTION.OFFICE.PP.S.NNNN.YYMMDDTHHMMZ-YYMMDDTHHMMZ/
_VTEC_RE = re.compile(
    r"/[A-Z]\.([A-Z]{3})\.([A-Z]{4})\.([A-Z]{2})\.([A-Z])\.(\d{4})"
    r"\.(\d{2})\d{4}T\d{4}Z-\d{6}T\d{4}Z/"
)


def _parse_vtec(vtec_str: str) -> dict[str, str]:
    """Parse a VTEC string into component fields; ``{}`` if it does not match."""
    m = _VTEC_RE.match(vtec_str)
    if not m:
        return {}
    return {
        "action": m.group(1),
        "office": m.group(2),
        "phenomena": m.group(3),
        "significance": m.group(4),
        "tracking": m.group(5),
        "year": m.group(6),
    }


def _nws_parameter(alert: CAPAlert, name: str) -> str:
    """First value of an NWS ``parameters`` entry, whose values are lists.

    ``CAPAlert.parameters`` is an untyped dict carrying each provider's native
    shape; NWS publishes ``{"AWIPSidentifier": ["AQABOU"]}`` where MeteoAlarm
    publishes a bare string, so both are accepted here.
    """
    raw = (alert.parameters or {}).get(name)
    if isinstance(raw, str):
        return raw
    if isinstance(raw, (list, tuple)) and raw:
        return str(raw[0])
    return ""


# VTEC significance → severity tier (NWS).
_VTEC_SIG_SEVERITY = {
    "W": "severe",  # Warning
    "A": "moderate",  # Watch
    "Y": "minor",  # Advisory
    "S": "unknown",  # Statement
}

# Phenomena codes that escalate a Warning to "extreme".
_VTEC_EXTREME_PHENOMENA = {"TO", "EW"}  # Tornado, Extreme Wind


def nws_vtec_severity(alert: CAPAlert) -> str | None:
    """Derive severity from the VTEC string (authoritative for NWS).

    ``None`` — no VTEC, or one the pattern does not recognize — hands the
    decision back to the CAP ``severity`` string.
    """
    parsed = _parse_vtec(_nws_parameter(alert, "VTEC"))
    sig = parsed.get("significance", "")
    if not sig:
        return None
    # Tornado/Extreme Wind warnings are "extreme", not just "severe"
    if sig == "W" and parsed["phenomena"] in _VTEC_EXTREME_PHENOMENA:
        return "extreme"
    return _VTEC_SIG_SEVERITY.get(sig, "unknown")


# ---------------------------------------------------------------------------
# NWS re-issue collapse
# ---------------------------------------------------------------------------
#
# A VTEC string is a supersession protocol: it carries a stable event identity
# across every revision, which is what ``_compute_alert_id`` keys on. NWS
# products published *without* one have no such protocol — each re-transmission
# is a fresh ``messageType: Alert`` with an empty ``<references>`` and a new
# ``urn:oid:`` identifier, and the message it replaces stays active until its
# own ``expires``. Hashing that identifier mints an entity per transmission, so
# one running advisory reads as a pile of duplicates.
#
# Measured on the national feed 2026-08-06: 23 of 65 active non-VTEC alerts
# were surplus re-issues (35%), the deepest cluster six messages of one Air
# Quality Alert, and ``<references>`` was populated on none of the 65 — so the
# store's reference-based supersession path cannot see them either.


def _nws_reissue_key(alert: CAPAlert) -> tuple[str, str, tuple[str, ...]] | None:
    """Content key for a re-issuable NWS product, or ``None`` to leave it alone.

    ``AWIPSidentifier`` names the product *and* the issuing office (``AQABOU``
    = Air Quality Alert out of Boulder), which is precisely the slot a
    re-transmission supersedes. ``event`` guards one office publishing two
    hazards under a single product, and the UGC set keeps genuinely concurrent
    advisories apart — the sampled feed carried two live ``AQABOU`` groups over
    different county sets, which must stay two entities.

    Returns ``None`` — meaning "keep the per-message identity" — for anything
    VTEC-bearing, and for a degenerate key naming neither product nor area.
    Refusing to collapse on an unknown is the fail-open direction: a duplicate
    entity is a nuisance, a silently dropped alert is not.
    """
    if _nws_parameter(alert, "VTEC"):
        return None
    awips = _nws_parameter(alert, "AWIPSidentifier")
    ugc = tuple(sorted(alert.geocodes.get("UGC", ())))
    if not awips and not ugc:
        return None
    return (awips, alert.event, ugc)


def _reissue_recency(alert: CAPAlert) -> tuple[int, float, str]:
    """Recency ordering for ``max``: a parseable ``sent`` beats an unparseable
    one, ties broken on identifier so the winner is deterministic.

    Deliberately not ``ts_sort_key``, which sorts unparseable values *last* for
    ascending callers — under ``max`` that would hand the group to the one
    message whose timestamp could not be read.
    """
    parsed = parse_instant(alert.sent)
    if parsed is None:
        return (0, 0.0, alert.identifier)
    return (1, parsed.timestamp(), alert.identifier)


def collapse_nws_reissues(alerts: list[CAPAlert], ctx: StageContext) -> list[CAPAlert]:
    """Keep the newest transmission of each non-VTEC NWS product, re-minting its
    id from the content key.

    Both halves are load-bearing. Dropping the older messages alone would still
    churn the entity id on every re-transmission — the failure issue #37
    documents for MeteoFrance, where an id that rolls over breaks any automation
    or card referencing it. Re-minting alone would collapse the group onto one
    id and leave the alert store, which keys incoming alerts by id, to pick the
    winner by list order; NWS returns newest-first, so the *oldest* message
    would win.

    The newest by ``sent`` supplies the record wholesale rather than blending
    fields, for the reason ``_merge_run`` gives: a blended record can contradict
    itself. It is the right choice operationally too — a re-transmission
    restates the currently-running advisory, so its window is the live one.
    Verified across every multi-message cluster in the national sample: the
    newest member was already in effect in all of them, never pending.

    No window component enters the key, which is what retires a finished-but-
    unexpired advisory. NWS stamps these with an ``expires`` well past the
    window they describe (the sampled Denver cluster carried a Wed→Thu advisory
    expiring Friday 09:00), so keying on the window would keep it alongside the
    live one as a second entity.
    """
    keyed: dict[tuple[str, str, tuple[str, ...]], list[CAPAlert]] = {}
    passthrough: list[CAPAlert] = []
    for alert in alerts:
        key = _nws_reissue_key(alert)
        if key is None:
            passthrough.append(alert)
        else:
            keyed.setdefault(key, []).append(alert)

    collapsed: list[CAPAlert] = []
    for (awips, event, ugc), members in keyed.items():
        newest = max(members, key=_reissue_recency)
        collapsed.append(
            replace(
                newest,
                id=episode_id(
                    newest.sender,
                    f"{awips}|{event}",
                    ugc,
                    "",
                    fallback=newest.identifier or newest.id,
                ),
            )
        )
    return passthrough + collapsed


# ---------------------------------------------------------------------------
# NWS segment merge
# ---------------------------------------------------------------------------
#
# NWS writes one product in segments, each with its own zones, its own text and
# often its own end time, and the API serves each segment as its own feature.
# Every segment carries the same VTEC event tuple, so ``_compute_alert_id``
# gives them all one id. The alert store keys by id, so without this stage the
# last segment in the list replaced the others (issue #463).
#
# Measured on the national feed 2026-12-03: 38 of 383 VTEC ids were shared by
# 116 features, so 78 of 461 features were dropped. All 38 were segments of one
# product (same ``sent``), no two shared a zone, severity never differed, the
# description differed in all 38 and ``ends`` in 20, by 8 hours at the median.
#
# A per-segment id is not an answer: the zone sets move between the products of
# one event. Over 24 h of the national feed (2026-12-01), the grouping changed
# at least once in 26 of 39 multi-segment events with two or more products, and
# 47 of 238 new segments did not have the zone set of any segment before them.


def _unique(values: Iterable[str]) -> list[str]:
    """``values`` without blanks or repeats, first occurrence first."""
    return list(dict.fromkeys(v for v in values if v))


def _segment_order(alert: CAPAlert) -> tuple[tuple[str, ...], str]:
    """A segment's place in the merged alert: by its zones, so the
    ``segments`` list reads the same on every poll whatever order the feed
    used."""
    return (tuple(sorted(alert.geocodes.get("UGC", ()))), alert.identifier)


def _sent_at(alert: CAPAlert) -> float:
    """When the message was sent, 0.0 where the feed gave no usable time."""
    sent = parse_instant(alert.sent)
    return sent.timestamp() if sent else 0.0


def _last_to_end(alert: CAPAlert) -> tuple[float, bool, float, str]:
    """Ordering for ``max``: the segment in effect longest. No ``ends`` is
    VTEC's "until further notice", which outlasts any stated end.

    A later product ranks ahead of an earlier one whatever their ends. The
    segments of one product share ``sent``, so among them this decides
    nothing; it only keeps an earlier product's message NWS still lists from
    supplying the content over the product that replaced it.
    """
    ends = parse_instant(alert.ends or "")
    return (
        _sent_at(alert),
        ends is None,
        ends.timestamp() if ends else 0.0,
        alert.identifier,
    )


def _extreme_instant(values: Iterable[str], *, latest: bool) -> str:
    """The earliest or latest of ``values`` as published, ``""`` when none
    parses."""
    parsed = [(at, raw) for raw in values if (at := parse_instant(raw)) is not None]
    if not parsed:
        return ""
    return (max if latest else min)(parsed)[1]


def _merged_geometry(segments: list[CAPAlert]) -> dict[str, Any] | None:
    """Every segment's polygons as one shape; one segment's own shape when the
    rest have none or one is not polygonal."""
    shapes = [s.geometry for s in segments if s.geometry]
    if len(shapes) < 2:
        return shapes[0] if shapes else None
    polygons: list[Any] = []
    for shape in shapes:
        if shape.get("type") == "Polygon":
            polygons.append(shape.get("coordinates"))
        elif shape.get("type") == "MultiPolygon":
            polygons.extend(shape.get("coordinates") or [])
        else:
            return shapes[0]
    return {"type": "MultiPolygon", "coordinates": polygons}


_SEGMENT_TEXT_FIELDS: tuple[str, ...] = (
    "identifier",
    "area_desc",
    "onset",
    "expires",
    "ends",
    "headline",
    "description",
    "instruction",
)


def _segment_record(
    segment: CAPAlert, distances_km: Mapping[str, float | None] | None
) -> dict[str, Any]:
    """One ``segments`` entry: what this segment's own message said, and how
    far it lies from the position where the provider measured that."""
    record: dict[str, Any] = {
        name: value
        for name in _SEGMENT_TEXT_FIELDS
        if (value := getattr(segment, name))
    }
    if segment.geocodes:
        record["geocodes"] = {
            scheme: list(codes) for scheme, codes in segment.geocodes.items()
        }
    if distances_km is not None:
        distance = distances_km.get(segment.identifier)
        if distance is not None:  # 0.0 is a distance: the segment applies here
            record["distance_km"] = distance
    return record


def _nearness(
    segment: CAPAlert, distances_km: Mapping[str, float | None] | None
) -> tuple[bool, float]:
    """Ordering for ``min``: the segment nearest the position, one that could
    not be measured after every one that could.

    With no placement every segment is at 0: the service matched the entry's
    zones or point itself, so each segment it returned applies there.
    """
    if distances_km is None:
        return (False, 0.0)
    distance = distances_km.get(segment.identifier)
    return (True, 0.0) if distance is None else (False, distance)


def _content_segment(
    segments: list[CAPAlert], distances_km: Mapping[str, float | None] | None
) -> CAPAlert:
    """The segment whose content the merged alert carries: the nearest, and
    among equally near ones the last to end."""
    nearest = min(_nearness(s, distances_km) for s in segments)
    return max(
        (s for s in segments if _nearness(s, distances_km) == nearest),
        key=_last_to_end,
    )


def _zones(alert: CAPAlert) -> frozenset[str]:
    return frozenset(alert.geocodes.get("UGC", ()))


def _in_effect(messages: list[CAPAlert]) -> list[CAPAlert]:
    """The messages of one event that still speak for it, in the order given.

    Sharing an id does not make two messages segments of one product. NWS
    keeps two other kinds listed beside them, and neither belongs in the
    merged alert (measured on the national feed 2026-12-16: 4 of 65 shared
    ids, 3 of the first kind and 1 of the second):

    - A message that cancels or upgrades the event for its own zones (VTEC
      ``CAN`` or ``UPG``). It stays listed for hours past an ``expires``
      minutes after it was sent. Merged, its zones joined the live alert's
      area, and on a tie of end times its "has been cancelled" text could
      become the alert's content. It is left out while any other message of
      the event is listed; an event with nothing else keeps it, and it ends
      as it did before.
    - An earlier product's message whose zones a later product covers in
      full. The later one replaced it. A later message that cancels or
      upgrades a zone covers it too: it is the later word for that zone, even
      though it is not kept itself. An earlier message that still holds a zone
      no later one names is kept: nothing else speaks for that zone.

    When nothing in effect is left, the cancelling and upgrading messages are
    what the event last said, and they are kept so it ends as it did before.
    """
    replaced = [m for m in messages if nws_product_replaced(m)]
    live = [m for m in messages if not nws_product_replaced(m)]
    kept: list[CAPAlert] = []
    for message in live:
        sent = _sent_at(message)
        later = frozenset().union(
            *(_zones(other) for other in messages if _sent_at(other) > sent)
        )
        zones = _zones(message)
        if not (zones and zones <= later):
            kept.append(message)
    # kept is empty only when later messages cover every live one, and what
    # covers the latest live message can only be a cancellation or an
    # upgrade; with no live message at all, every message is one. Either
    # way replaced is not empty here.
    return kept or replaced


def _merge_segments(
    segments: list[CAPAlert], distances_km: Mapping[str, float | None] | None
) -> CAPAlert:
    """One alert for the segments of one VTEC event.

    One segment supplies the content whole: headline, description,
    instruction, ``ends`` and VTEC. It is the segment written for where the
    entry is, so the nearest one, and the last to end among those equally
    near. Segments differ in substance (5 to 10 inches of snow in one, 2 to 4
    in the next, end times 8 hours apart at the median), so another zone's
    text is the wrong text however long it runs. Where the service did the
    matching every segment applies and the last to end is the whole rule.

    No text is joined, for the reason ``collapse_nws_reissues`` gives, and
    because a description no forecaster wrote is not ours to publish. What
    every other segment said goes to ``segments``, one entry per message.

    Two things do span the segments, as they do in the MeteoAlarm day merge.
    The area is the union: zones, geocodes, shapes. And the window is widened,
    earliest ``onset`` and ``effective``, latest ``expires``, so the alert is
    live while any covered zone is.
    """
    ordered = sorted(segments, key=_segment_order)
    base = _content_segment(ordered, distances_km)
    geocodes: dict[str, list[str]] = {}
    for segment in ordered:
        for scheme, codes in segment.geocodes.items():
            geocodes.setdefault(scheme, []).extend(codes)
    return replace(
        base,
        onset=_extreme_instant((s.onset for s in ordered), latest=False) or base.onset,
        effective=_extreme_instant((s.effective for s in ordered), latest=False)
        or base.effective,
        expires=_extreme_instant((s.expires for s in ordered), latest=True)
        or base.expires,
        area_desc="; ".join(
            _unique(part.strip() for s in ordered for part in s.area_desc.split(";"))
        ),
        geocodes=geocodes_from(geocodes),
        geometry=_merged_geometry(ordered),
        is_marine=any(s.is_marine for s in ordered),
        references=tuple(_unique(r for s in ordered for r in s.references)),
        segments=tuple(_segment_record(s, distances_km) for s in ordered),
    )


def merge_nws_segments(alerts: list[CAPAlert], ctx: StageContext) -> list[CAPAlert]:
    """Fold the segments of one VTEC event into one alert (issue #463).

    Only VTEC alerts are touched, and only where two or more share an id; the
    merged alert sits where the event's first segment sat. A message that
    cancels or upgrades its own zones, or that a later product replaced, is
    not a segment and is left out first (``_in_effect``). A non-VTEC product
    keeps its per-message id here and is ``collapse_nws_reissues``'s to handle.
    ``ctx.distances_km``, where the provider placed the alerts itself, decides
    which segment's content the merged alert carries.
    """
    groups: dict[str, list[CAPAlert]] = {}
    for alert in alerts:
        if _nws_parameter(alert, "VTEC"):
            groups.setdefault(alert.id, []).append(alert)

    out: list[CAPAlert] = []
    for alert in alerts:
        if not _nws_parameter(alert, "VTEC"):
            out.append(alert)
            continue
        listed = groups.pop(alert.id, None)
        if listed is None:  # a later segment of an event already emitted
            continue
        segments = _in_effect(listed) if len(listed) > 1 else listed
        out.append(
            segments[0]
            if len(segments) == 1
            else _merge_segments(segments, ctx.distances_km)
        )
    return out


NWS_REISSUE_STAGES: tuple[PipelineStage, ...] = (
    PipelineStage("merge", merge_nws_segments),
    PipelineStage("merge", collapse_nws_reissues),
)


# How long an alert NWS still lists stays live past its ``expires`` while the
# follow-up product is due (issue #470). Sized from 24 h of the active feed
# read every 5 minutes (2026-12-01 19:10Z onward, 288 polls): the latest
# follow-ups landed 202 minutes after ``expires`` (a New Orleans Dense Fog
# Advisory) and 336 minutes after (a San Diego Small Craft Advisory). Six
# hours covers both. It applies only while the alert is listed and stops at
# ``ends``, so what it costs is Alaska's unreplaceable marine products
# showing for up to six hours past ``expires`` where they used to drop.
NWS_EXPIRES_GRACE = timedelta(hours=6)

# VTEC actions that end the event for the message's area: cancelled, or
# upgraded to another event that carries on under its own id. The grace exists
# for a follow-up that is late, and neither has one coming. In the same 24 h
# capture the four ``UPG`` messages (Gale Watches, one office) stayed listed
# for about a day past an ``expires`` 16 minutes after they were sent, and no
# later message of their event followed. ``EXP`` is left out on purpose: none
# of its 44 messages was listed past ``expires``, and 3 were followed by a
# later message of the same event.
_VTEC_REPLACED_ACTIONS = frozenset({"CAN", "UPG"})


def nws_product_replaced(alert: CAPAlert) -> bool:
    """Whether this message cancels or upgrades its event, by VTEC action."""
    action = _parse_vtec(_nws_parameter(alert, "VTEC")).get("action")
    return action in _VTEC_REPLACED_ACTIONS


# The collapse is a stage rather than an ``identity`` hook because a
# per-alert rewrite cannot also discard the messages it superseded, and
# leaving that to the store's id-keyed last-write-wins would pick the
# oldest of them off a newest-first feed.
NWS_CONVENTIONS = SourceConventions(
    marine_code_prefixes=NWS_MARINE_UGC_PREFIXES,
    severity=nws_vtec_severity,
    icon=nws_icon,
    stages=NWS_REISSUE_STAGES,
    # NWSProvider._fetch_cancellations goes and gets the VTEC CAN
    # products the active endpoint never carries.
    discovers_terminations=True,
    # The active feed keeps an alert past ``expires`` until its follow-up
    # lands, and drops it at ``ends``.
    expires_grace=NWS_EXPIRES_GRACE,
    grace_exempt=nws_product_replaced,
)


# What this provider declares, keyed as ``conventions_for`` resolves it.
CONVENTIONS: Mapping[str, SourceConventions] = MappingProxyType(
    {
        "nws": NWS_CONVENTIONS,
    }
)
