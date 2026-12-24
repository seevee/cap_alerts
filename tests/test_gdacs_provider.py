"""Tests for the GDACS provider — two RSS indexes → CAPAlert + episode GeoJSON."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from custom_components.cap_alerts.const import (
    CONF_ALERT_LEVEL,
    CONF_GDACS_EVENT_TYPES,
    CONF_GPS_LOC,
    CONF_TIMEOUT,
    GDACS_INDEX_STAND_IN_LIMIT,
    GDACS_RSS_24H_URL,
    GDACS_RSS_CURRENT_URL,
)
from custom_components.cap_alerts.model import CAPAlert
from custom_components.cap_alerts.normalize import _bbox_from_geometry
from custom_components.cap_alerts.providers import ProviderError
from custom_components.cap_alerts.providers import cap_content_cache as _cap_cache_mod
from custom_components.cap_alerts.providers import gdacs as _gdacs_mod
from custom_components.cap_alerts.providers.geometry import geometry_from_shapes
from tests.conftest import StubSession

_FIXTURES = Path(__file__).parent / "fixtures"


CAPContentCache = _cap_cache_mod.CAPContentCache
GDACSProvider = _gdacs_mod.GDACSProvider
_parse_index = _gdacs_mod._parse_index
_merge_indexes = _gdacs_mod._merge_indexes
_geojson_url = _gdacs_mod._geojson_url
_shapes_from_geojson = _gdacs_mod._shapes_from_geojson
_compute_gdacs_id = _gdacs_mod._compute_gdacs_id


# (eventtype, eventid, episodeid) for each fixture event. The cyclone carries
# the *newer* episode from the 24-hour index, which is the one that must win.
_EQ_GREEN = ("EQ", "1556861", "1723786")
_EQ_RED = ("EQ", "1556999", "1724001")
_TC_ORANGE = ("TC", "1001297", "52")
_TC_ORANGE_STALE = ("TC", "1001297", "50")
_VO_GREEN = ("VO", "1200455", "3")
_EQ_24H_ONLY = ("EQ", "1556844", "1723762")


# Most tests want every fixture event, and the provider's own default floor is
# Orange (see GDACS_DEFAULT_ALERT_LEVEL), so they ask for Green explicitly. The
# default itself is covered by test_unset_alert_level_defaults_to_orange.
_ALL_LEVELS = {CONF_ALERT_LEVEL: "Green"}


def _fixture(name: str) -> str:
    return (_FIXTURES / name).read_text(encoding="utf-8")


def _alert_id(event: tuple[str, str, str]) -> str:
    return _compute_gdacs_id(event[0], event[1])


def _geo_url(event: tuple[str, str, str]) -> str:
    event_type, event_id, episode_id = event
    return (
        f"https://www.gdacs.org/contentdata/resources/{event_type}/{event_id}"
        f"/geojson_{event_id}_{episode_id}.geojson"
    )


# The earthquake fixture's own ring, and three elsewhere on the planet — the
# GPS tests need the derived payloads to cover somewhere the fixture does not.
_RUSSIA_BOX = (156.0, 49.0, 158.0, 51.0)
_CHILE_BOX = (-73.0, -34.0, -71.0, -32.0)
_PAKISTAN_BOX = (66.0, 25.0, 68.0, 27.0)
_INDONESIA_BOX = (105.0, -7.0, 107.0, -5.0)


def _eq_geojson(box: tuple[float, float, float, float]) -> str:
    """Re-key the earthquake GeoJSON fixture onto another circle.

    The indexes list five events but only two distinct GeoJSON shapes are worth
    keeping on disk; the rest differ from the earthquake payload only in where
    the circle sits.
    """
    min_lon, min_lat, max_lon, max_lat = box
    payload = json.loads(_fixture("gdacs_geojson_eq.geojson"))
    payload["features"][0]["geometry"]["coordinates"] = [
        (min_lon + max_lon) / 2,
        (min_lat + max_lat) / 2,
    ]
    payload["features"][1]["geometry"]["coordinates"] = [
        [
            [min_lon, min_lat],
            [max_lon, min_lat],
            [max_lon, max_lat],
            [min_lon, max_lat],
            [min_lon, min_lat],
        ]
    ]
    return json.dumps(payload)


def _full_responses() -> dict[str, Any]:
    return {
        GDACS_RSS_CURRENT_URL: _fixture("gdacs_rss.xml"),
        GDACS_RSS_24H_URL: _fixture("gdacs_rss_24h.xml"),
        _geo_url(_EQ_GREEN): _fixture("gdacs_geojson_eq.geojson"),
        _geo_url(_EQ_RED): _eq_geojson(_CHILE_BOX),
        _geo_url(_TC_ORANGE): _fixture("gdacs_geojson_tc.geojson"),
        _geo_url(_VO_GREEN): _eq_geojson(_INDONESIA_BOX),
        _geo_url(_EQ_24H_ONLY): _eq_geojson(_PAKISTAN_BOX),
    }


# ---------------------------------------------------------------------------
# Index parsing and merging
# ---------------------------------------------------------------------------


def _identities(items) -> list[tuple[str, str, str]]:
    return [(i.event_type, i.event_id, i.episode_id) for i in items]


def test_parse_index_extracts_the_whole_record():
    items = _parse_index(_fixture("gdacs_rss.xml"))
    assert _identities(items) == [_EQ_GREEN, _EQ_RED, _TC_ORANGE_STALE, _VO_GREEN]
    quake = items[0]
    assert quake.alert_level == "Green"
    assert quake.country == "Russia"
    assert quake.iso3 == "RUS"
    assert quake.is_current == "true"
    assert quake.severity_text == "Magnitude 4.8M, Depth:82.521km"
    assert quake.link.endswith("eventtype=EQ&eventid=1556861")


def test_geojson_url_built_from_the_episode():
    """The episode in the path is what makes the URL safe to cache forever."""
    assert _geojson_url(_parse_index(_fixture("gdacs_rss.xml"))[0]) == (
        "https://www.gdacs.org/contentdata/resources/EQ/1556861"
        "/geojson_1556861_1723786.geojson"
    )


def test_parse_index_event_type_filter():
    """An EQ-only selection drops the cyclone and the volcano."""
    items = _parse_index(_fixture("gdacs_rss.xml"), event_types=["EQ"])
    assert _identities(items) == [_EQ_GREEN, _EQ_RED]


def test_parse_index_empty_event_types_keeps_everything():
    """Deselecting every type means "no narrowing", not "no alerts"."""
    items = _parse_index(_fixture("gdacs_rss.xml"), event_types=[])
    assert len(items) == 4


def test_parse_index_alert_level_threshold():
    """An Orange floor drops both green events and keeps orange and red."""
    items = _parse_index(_fixture("gdacs_rss.xml"), min_level="Orange")
    assert _identities(items) == [_EQ_RED, _TC_ORANGE_STALE]


def test_parse_index_red_threshold_keeps_only_red():
    items = _parse_index(_fixture("gdacs_rss.xml"), min_level="Red")
    assert _identities(items) == [_EQ_RED]


def test_parse_index_green_threshold_keeps_everything():
    assert len(_parse_index(_fixture("gdacs_rss.xml"), min_level="Green")) == 4


def test_parse_index_unknown_level_fails_open():
    """A level GDACS has not published before must not silently vanish."""
    feed = _fixture("gdacs_rss.xml").replace(
        "<gdacs:alertlevel>Green</gdacs:alertlevel>",
        "<gdacs:alertlevel>Chartreuse</gdacs:alertlevel>",
        1,
    )
    assert _EQ_GREEN in _identities(_parse_index(feed))


def test_parse_index_unknown_level_survives_a_raised_floor():
    """Unrankable is not lowest: a label plausibly *above* Red must not be
    dropped for exactly the users who raised the floor to keep the severe end."""
    feed = _fixture("gdacs_rss.xml").replace(
        "<gdacs:alertlevel>Green</gdacs:alertlevel>",
        "<gdacs:alertlevel>Chartreuse</gdacs:alertlevel>",
        1,
    )
    assert _identities(_parse_index(feed, min_level="Red")) == [_EQ_GREEN, _EQ_RED]


def test_parse_index_unknown_floor_means_no_floor():
    """Defensive: the options flow only offers known levels, but a floor the
    parser cannot rank must widen the filter, not empty it."""
    assert len(_parse_index(_fixture("gdacs_rss.xml"), min_level="Chartreuse")) == 4


def test_parse_index_combined_filters():
    items = _parse_index(
        _fixture("gdacs_rss.xml"), event_types=["EQ", "TC"], min_level="Orange"
    )
    assert _identities(items) == [_EQ_RED, _TC_ORANGE_STALE]


def test_parse_index_empty_feed_returns_empty():
    assert (
        _parse_index(
            '<?xml version="1.0"?><rss version="2.0"><channel>'
            "<title>Empty</title></channel></rss>"
        )
        == []
    )


def test_parse_index_skips_items_without_identity():
    """Without both fields neither the geometry URL nor the alert id can be built."""
    feed = (
        '<?xml version="1.0"?>'
        '<rss version="2.0" xmlns:gdacs="http://www.gdacs.org"><channel>'
        "<item><title>No id</title><gdacs:eventtype>EQ</gdacs:eventtype>"
        "<gdacs:alertlevel>Green</gdacs:alertlevel></item>"
        "<item><title>Complete</title><gdacs:eventtype>EQ</gdacs:eventtype>"
        "<gdacs:eventid>42</gdacs:eventid><gdacs:episodeid>1</gdacs:episodeid>"
        "<gdacs:alertlevel>Green</gdacs:alertlevel></item>"
        "</channel></rss>"
    )
    assert _identities(_parse_index(feed)) == [("EQ", "42", "1")]


def test_merge_keeps_the_more_recently_modified_episode():
    """The cyclone is in both indexes; the newer episode has to win."""
    merged = _merge_indexes(
        _parse_index(_fixture("gdacs_rss.xml")),
        _parse_index(_fixture("gdacs_rss_24h.xml")),
    )
    cyclone = [i for i in merged if i.event_type == "TC"]
    assert len(cyclone) == 1
    assert cyclone[0].episode_id == "52"


def test_merge_is_order_independent():
    """Whichever index answers first, the newest episode is the one kept."""
    current = _parse_index(_fixture("gdacs_rss.xml"))
    recent = _parse_index(_fixture("gdacs_rss_24h.xml"))
    forwards = {
        (i.event_type, i.event_id): i.episode_id
        for i in _merge_indexes(current, recent)
    }
    backwards = {
        (i.event_type, i.event_id): i.episode_id
        for i in _merge_indexes(recent, current)
    }
    assert forwards == backwards


# ---------------------------------------------------------------------------
# GeoJSON
# ---------------------------------------------------------------------------


def test_shapes_from_geojson_splits_rings_and_points():
    rings, points = _shapes_from_geojson(_fixture("gdacs_geojson_eq.geojson"))
    assert points == [[157.0, 50.0]]
    assert len(rings) == 1
    assert rings[0][0] == [156.0, 49.0]


def test_shapes_from_geojson_excludes_forecast_features():
    """A cyclone's track, cone and wind radii describe where it might go."""
    rings, points = _shapes_from_geojson(_fixture("gdacs_geojson_tc.geojson"))
    assert len(rings) == 1  # Poly_Orange only
    assert rings[0][0] == [130.0, 31.0]
    assert points == [[130.5, 31.5]]


def test_shapes_from_geojson_keeps_an_unknown_class():
    """Over-coverage is recoverable; a silently empty geometry is not."""
    payload = json.loads(_fixture("gdacs_geojson_eq.geojson"))
    payload["features"][1]["properties"]["Class"] = "Poly_SomethingNew"
    rings, _ = _shapes_from_geojson(json.dumps(payload))
    assert len(rings) == 1


def _flood_without(klass: str) -> str:
    """The flood fixture minus one feature class."""
    payload = json.loads(_fixture("gdacs_geojson_fl.geojson"))
    payload["features"] = [
        f for f in payload["features"] if f["properties"]["Class"] != klass
    ]
    return json.dumps(payload)


def test_shapes_from_geojson_prefers_the_footprint_to_the_country_outline():
    """A flood file carries the affected area and the outline of the whole
    country it is in; merging both makes the alert span the country (#195).

    The fixture is FL 1103888 episode 91 trimmed down: three affected rings
    on Long Island Sound, and a country layer reaching Hawaii.
    """
    rings, points = _shapes_from_geojson(_fixture("gdacs_geojson_fl.geojson"))
    assert len(rings) == 3  # Poly_Affected's ring count, Poly_Global's 3 gone
    assert points == [[-73.3711, 41.119]]
    min_lon, min_lat, max_lon, max_lat = _bbox_from_geometry(
        geometry_from_shapes(rings, points)
    )
    assert -75.0 < min_lon and max_lon < -71.0
    assert 40.5 < min_lat and max_lat < 42.0


def test_shapes_from_geojson_keeps_the_country_outline_without_a_footprint():
    """Coarse beats empty: with no affected area in the file, the country
    outline is the only place the flood is, so it stays."""
    rings, _ = _shapes_from_geojson(_flood_without("Poly_Affected"))
    assert len(rings) == 3  # Poly_Global's own ring count
    min_lon, *_ = _bbox_from_geometry(geometry_from_shapes(rings, []))
    assert min_lon < -150.0  # reaches Hawaii


def test_shapes_from_geojson_rejects_the_html_miss():
    """GDACS answers a missing file with HTTP 200 and a web page, so content
    is the only thing that distinguishes a real payload from a miss."""
    assert _shapes_from_geojson("<!DOCTYPE html><html><body>GDACS</body></html>") == (
        [],
        [],
    )


# ---------------------------------------------------------------------------
# Provider flow
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_geometry_fetches_carry_their_own_timeout():
    """A geometry file is not a CAP body: the largest weigh megabytes and
    gdacs.org serves them in anywhere from 5 s to over 20 s, so the cache's
    10 s default lost a quarter of the fetches (#196)."""
    session = StubSession(_full_responses())
    await GDACSProvider().async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
    )
    by_url = dict(zip(session.requested, session.request_timeouts))
    geometry_urls = [u for u in by_url if u.endswith(".geojson")]
    assert len(geometry_urls) == 5
    assert {by_url[u].total for u in geometry_urls} == {
        _gdacs_mod._GEOMETRY_FETCH_TIMEOUT
    }
    assert _gdacs_mod._GEOMETRY_FETCH_TIMEOUT > _cap_cache_mod.DEFAULT_FETCH_TIMEOUT


@pytest.mark.asyncio
async def test_geometry_phase_ends_before_the_poll_budget(monkeypatch, caplog):
    """A per-file ceiling protects one slow fetch; past one concurrency batch
    it would hand the poll's own timeout the whole entry. So the phase has a
    deadline of its own, and a fetch still running there ships its alert
    without geometry, the way one lost fetch always has (#196)."""
    slow_url = _geo_url(_EQ_RED)
    original = CAPContentCache.get_or_fetch

    async def slow_for_one(self, session, url, **kwargs):
        if url == slow_url:
            await asyncio.sleep(5)
        return await original(self, session, url, **kwargs)

    monkeypatch.setattr(CAPContentCache, "get_or_fetch", slow_for_one)
    monkeypatch.setattr(_gdacs_mod, "_GEOMETRY_PHASE_MARGIN", 0)
    alerts = await GDACSProvider().async_fetch(
        StubSession(_full_responses()),
        {},
        {**_ALL_LEVELS, CONF_TIMEOUT: 1},
        cap_content_cache=CAPContentCache(),
    )
    by_id = {a.id: a for a in alerts}
    assert len(by_id) == 5  # every alert still ships
    assert by_id[_alert_id(_EQ_RED)].geometry is None
    assert by_id[_alert_id(_EQ_GREEN)].geometry is not None
    assert by_id[_alert_id(_TC_ORANGE)].geometry is not None
    budget_lines = [r for r in caplog.records if "reached the poll budget" in r.message]
    assert len(budget_lines) == 1
    assert "1 of 5 fetches unfinished" in budget_lines[0].message


async def _poll(provider, responses, options=None, **kwargs):
    """One coordinator-shaped poll with a fresh cache, so a miss is a miss."""
    return await provider.async_fetch(
        StubSession(responses),
        {},
        {**_ALL_LEVELS, **(options or {})},
        cap_content_cache=CAPContentCache(),
        **kwargs,
    )


@pytest.mark.asyncio
async def test_lost_fetch_reuses_the_previous_polls_geometry(monkeypatch, caplog):
    """A stale footprint beats none (#203): the provider remembers the last
    usable shapes per event, and a fetch that fails or runs past the poll
    deadline ships them instead of nothing."""
    provider = GDACSProvider()
    first = {a.id: a for a in await _poll(provider, _full_responses())}
    red_geometry = first[_alert_id(_EQ_RED)].geometry
    assert red_geometry is not None

    # Second poll: the red quake's file answers 503.
    failing = {**_full_responses(), _geo_url(_EQ_RED): (503, "")}
    second = {a.id: a for a in await _poll(provider, failing)}
    assert second[_alert_id(_EQ_RED)].geometry == red_geometry
    assert second[_alert_id(_EQ_GREEN)].geometry == first[_alert_id(_EQ_GREEN)].geometry
    carried = [
        r for r in caplog.records if "carry a previous poll's geometry" in r.message
    ]
    assert len(carried) == 1
    assert "1 of 5 alerts" in carried[0].message

    # Third poll: the same file runs past the phase deadline instead.
    original = CAPContentCache.get_or_fetch

    async def slow_for_one(self, session, url, **kwargs):
        if url == _geo_url(_EQ_RED):
            await asyncio.sleep(5)
        return await original(self, session, url, **kwargs)

    monkeypatch.setattr(CAPContentCache, "get_or_fetch", slow_for_one)
    monkeypatch.setattr(_gdacs_mod, "_GEOMETRY_PHASE_MARGIN", 0)
    third = {
        a.id: a for a in await _poll(provider, _full_responses(), {CONF_TIMEOUT: 1})
    }
    assert third[_alert_id(_EQ_RED)].geometry == red_geometry


@pytest.mark.asyncio
async def test_geometry_memory_drops_when_the_event_leaves_the_index():
    """Withdrawal is the only end-of-life signal GDACS has, and the memory
    must not outlive it. Falling outside the entry's type filter is the same
    absence from the provider's side."""
    provider = GDACSProvider()
    await _poll(provider, _full_responses())
    assert ("EQ", _EQ_RED[1]) in provider._last_shapes

    await _poll(provider, _full_responses(), {CONF_GDACS_EVENT_TYPES: ["TC", "VO"]})
    assert ("EQ", _EQ_RED[1]) not in provider._last_shapes
    assert ("TC", _TC_ORANGE[1]) in provider._last_shapes

    failing = {**_full_responses(), _geo_url(_EQ_RED): (503, "")}
    alerts = {a.id: a for a in await _poll(provider, failing)}
    assert alerts[_alert_id(_EQ_RED)].geometry is None


@pytest.mark.asyncio
async def test_geometry_memory_never_invents_a_shape(caplog):
    """An event that never had usable geometry stays shape-less on a lost
    fetch; there is nothing to carry and nothing to log."""
    provider = GDACSProvider()
    html_miss = {
        **_full_responses(),
        _geo_url(_EQ_RED): "<!DOCTYPE html><html><body>GDACS</body></html>",
    }
    await _poll(provider, html_miss)
    assert ("EQ", _EQ_RED[1]) not in provider._last_shapes

    failing = {**_full_responses(), _geo_url(_EQ_RED): (503, "")}
    alerts = {a.id: a for a in await _poll(provider, failing)}
    assert alerts[_alert_id(_EQ_RED)].geometry is None
    assert not [r for r in caplog.records if "previous poll" in r.message]


@pytest.mark.asyncio
async def test_fetch_global_unions_both_indexes():
    session = StubSession(_full_responses())
    alerts = await GDACSProvider().async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
    )

    assert len(alerts) == 5
    assert all(a.provider == "gdacs" for a in alerts)
    # Neither index contains the other: the cyclone comes from both, the
    # Pakistan quake only from the 24-hour one.
    assert _alert_id(_EQ_24H_ONLY) in {a.id for a in alerts}

    by_id = {a.id: a for a in alerts}
    quake = by_id[_alert_id(_EQ_GREEN)]
    # The hero case: a non-weather alert on the same model as the rest.
    assert quake.category == "Geo"
    assert quake.event == "Earthquake"
    assert quake.certainty == "Observed"
    assert quake.area_desc == "Russia"
    assert quake.identifier == "GDACS_EQ_1556861_1723786"
    assert quake.geometry is not None and quake.geometry["type"] == "Polygon"
    assert quake.sender_name == "Global Disaster Alert and Coordination System"

    cyclone = by_id[_alert_id(_TC_ORANGE)]
    assert cyclone.category == "Met"
    assert cyclone.event == "Tropical Cyclone"
    # The newer episode from the 24-hour index, not the stale one.
    assert cyclone.identifier == "GDACS_TC_1001297_52"


@pytest.mark.asyncio
async def test_timestamps_are_iso_and_expires_is_never_set():
    """``todate`` is the last observation, in the past for live events — putting
    it in ``expires`` would mark every GDACS alert terminal on arrival."""
    session = StubSession(_full_responses())
    alerts = await GDACSProvider().async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
    )
    quake = next(a for a in alerts if a.id == _alert_id(_EQ_GREEN))
    assert quake.onset == "2026-08-08T05:39:00+00:00"
    assert quake.sent == "2026-08-08T06:10:00+00:00"
    assert quake.expires == ""
    assert quake.ends is None
    assert quake.parameters["todate"] == "2026-08-08T05:39:00+00:00"


@pytest.mark.asyncio
async def test_severity_comes_from_the_alert_level():
    """There is no CAP body to read a <severity> from, and GDACS's own bodies
    carry a near-constant one per hazard type; the alert level is the per-event
    impact judgement."""
    session = StubSession(_full_responses())
    alerts = await GDACSProvider().async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
    )
    by_id = {a.id: a for a in alerts}
    assert by_id[_alert_id(_EQ_GREEN)].severity == "Minor"
    assert by_id[_alert_id(_TC_ORANGE)].severity == "Severe"
    assert by_id[_alert_id(_EQ_RED)].severity == "Extreme"


@pytest.mark.asyncio
async def test_filters_apply_before_any_geometry_fetch():
    """The volume guard: filtered-out events cost no geometry request at all."""
    session = StubSession(_full_responses())
    alerts = await GDACSProvider().async_fetch(
        session,
        {},
        {CONF_GDACS_EVENT_TYPES: ["EQ"], CONF_ALERT_LEVEL: "Red"},
        cap_content_cache=CAPContentCache(),
    )
    assert [a.id for a in alerts] == [_alert_id(_EQ_RED)]
    assert sorted(session.requested) == sorted(
        [GDACS_RSS_CURRENT_URL, GDACS_RSS_24H_URL, _geo_url(_EQ_RED)]
    )


@pytest.mark.asyncio
async def test_identity_survives_an_episode_re_issue():
    """The proof point: a new episode id must not mint a second entity.

    GDACS re-issues the same event under ``GDACS_<type>_<eventid>_<episodeid>``
    with the episode segment bumped, so hashing that identifier — what WMO does
    with the CAP one — would fragment the lifecycle on every update.
    """
    reissued = (
        _fixture("gdacs_rss.xml")
        .replace(
            "<gdacs:episodeid>1723786</gdacs:episodeid>",
            "<gdacs:episodeid>1723999</gdacs:episodeid>",
        )
        .replace(
            "<gdacs:datemodified>Sat, 08 Aug 2026 06:10:00 GMT</gdacs:datemodified>",
            "<gdacs:datemodified>Sat, 08 Aug 2026 07:12:00 GMT</gdacs:datemodified>",
        )
    )
    responses = _full_responses()
    responses[GDACS_RSS_CURRENT_URL] = [_fixture("gdacs_rss.xml"), reissued]
    responses[_geo_url(("EQ", "1556861", "1723999"))] = _eq_geojson(_RUSSIA_BOX)
    session = StubSession(responses)

    provider = GDACSProvider()
    cache = CAPContentCache()
    first = await provider.async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=cache
    )
    second = await provider.async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=cache
    )

    before = next(a for a in first if a.id == _alert_id(_EQ_GREEN))
    after = next(a for a in second if a.id == _alert_id(_EQ_GREEN))
    # The event revised underneath a single, stable identity.
    assert before.identifier != after.identifier
    assert after.identifier == "GDACS_EQ_1556861_1723999"
    assert before.id == after.id
    assert {a.id for a in first} == {a.id for a in second}


@pytest.mark.asyncio
async def test_one_index_failing_degrades_to_the_other():
    """Losing a feed costs coverage, not the whole update — and must not read
    as every alert in it ending."""
    responses = _full_responses()
    responses[GDACS_RSS_CURRENT_URL] = (503, "")
    session = StubSession(responses)
    alerts = await GDACSProvider().async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
    )
    assert {a.id for a in alerts} == {_alert_id(_TC_ORANGE), _alert_id(_EQ_24H_ONLY)}


@pytest.mark.asyncio
async def test_both_indexes_failing_raises():
    """Nothing distinguishes a total outage from a world with no disasters, so
    the coordinator must not be handed an empty list."""
    session = StubSession(
        {GDACS_RSS_CURRENT_URL: (503, ""), GDACS_RSS_24H_URL: (503, "")}
    )
    with pytest.raises(ProviderError):
        await GDACSProvider().async_fetch(
            session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
        )


# An internal entity: defusedxml raises EntitiesForbidden, a DefusedXmlException
# (a ValueError), not ET.ParseError, so a handler for the latter misses it (#372).
_ENTITY_DOC = (
    '<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY e "x">]>'
    '<feed xmlns="http://www.w3.org/2005/Atom">&e;</feed>'
)


@pytest.mark.asyncio
async def test_both_indexes_with_an_internal_entity_raise_a_provider_error():
    session = StubSession(
        {GDACS_RSS_CURRENT_URL: _ENTITY_DOC, GDACS_RSS_24H_URL: _ENTITY_DOC}
    )
    with pytest.raises(ProviderError, match="malformed XML"):
        await GDACSProvider().async_fetch(
            session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
        )


@pytest.mark.asyncio
async def test_both_indexes_malformed_raises():
    session = StubSession(
        {
            GDACS_RSS_CURRENT_URL: "this is not xml <<>>",
            GDACS_RSS_24H_URL: "nor is this <<>>",
        }
    )
    with pytest.raises(ProviderError):
        await GDACSProvider().async_fetch(
            session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
        )


@pytest.mark.asyncio
async def test_empty_indexes_return_no_alerts():
    empty = (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        "<title>Empty</title></channel></rss>"
    )
    session = StubSession({GDACS_RSS_CURRENT_URL: empty, GDACS_RSS_24H_URL: empty})
    alerts = await GDACSProvider().async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
    )
    assert alerts == []


@pytest.mark.asyncio
async def test_geometry_fetch_failure_still_ships_the_alert():
    """A missing GeoJSON costs the polygon, not the alert — the text record is
    the whole point of reading the index rather than a CAP body."""
    responses = _full_responses()
    del responses[_geo_url(_TC_ORANGE)]  # StubSession answers 404 → None body
    session = StubSession(responses)
    alerts = await GDACSProvider().async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
    )
    cyclone = next(a for a in alerts if a.id == _alert_id(_TC_ORANGE))
    assert len(alerts) == 5
    assert cyclone.geometry is None
    assert cyclone.headline.startswith("Orange notification")


@pytest.mark.asyncio
async def test_html_body_is_treated_as_missing_geometry():
    """The HTTP-200-with-HTML miss is the normal case for several hazards."""
    responses = _full_responses()
    responses[_geo_url(_VO_GREEN)] = "<!DOCTYPE html><html><body>GDACS</body></html>"
    session = StubSession(responses)
    alerts = await GDACSProvider().async_fetch(
        session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
    )
    volcano = next(a for a in alerts if a.id == _alert_id(_VO_GREEN))
    assert volcano.geometry is None


@pytest.mark.asyncio
async def test_fetch_gps_inside_polygon():
    session = StubSession(_full_responses())
    alerts = await GDACSProvider().async_fetch(
        session,
        {CONF_GPS_LOC: "50.0,157.0"},
        _ALL_LEVELS,
        cap_content_cache=CAPContentCache(),
    )
    assert [a.id for a in alerts] == [_alert_id(_EQ_GREEN)]


@pytest.mark.asyncio
async def test_fetch_gps_outside_polygon():
    session = StubSession(_full_responses())
    alerts = await GDACSProvider().async_fetch(
        session,
        {CONF_GPS_LOC: "0.0,0.0"},
        _ALL_LEVELS,
        cap_content_cache=CAPContentCache(),
    )
    assert alerts == []


@pytest.mark.asyncio
async def test_gps_ignores_a_cyclone_forecast_track():
    """Inside the forecast cone is not inside the alert: the GPS filter answers
    "am I in the affected area", not "might this reach me in four days"."""
    session = StubSession(_full_responses())
    inside_impact = await GDACSProvider().async_fetch(
        session,
        {CONF_GPS_LOC: "31.5,130.5"},
        _ALL_LEVELS,
        cap_content_cache=CAPContentCache(),
    )
    assert [a.id for a in inside_impact] == [_alert_id(_TC_ORANGE)]

    session = StubSession(_full_responses())
    inside_cone = await GDACSProvider().async_fetch(
        session,
        {CONF_GPS_LOC: "31.5,141.5"},
        _ALL_LEVELS,
        cap_content_cache=CAPContentCache(),
    )
    assert inside_cone == []


@pytest.mark.asyncio
async def test_gps_flood_matches_the_footprint_not_the_country():
    """Before #195 every GPS scope in the United States matched a flood in
    Connecticut, because the country outline was part of the alert geometry.

    The flood payload is served under the green earthquake's URL: the RSS
    fixtures carry no flood, and the index record is irrelevant to where the
    rings land.
    """
    responses = _full_responses()
    responses[_geo_url(_EQ_GREEN)] = _fixture("gdacs_geojson_fl.geojson")

    denver = await GDACSProvider().async_fetch(
        StubSession(responses),
        {CONF_GPS_LOC: "39.6875,-105.0866"},
        _ALL_LEVELS,
        cap_content_cache=CAPContentCache(),
    )
    assert denver == []

    bridgeport = await GDACSProvider().async_fetch(
        StubSession(responses),
        {CONF_GPS_LOC: "41.18,-73.19"},
        _ALL_LEVELS,
        cap_content_cache=CAPContentCache(),
    )
    assert [a.id for a in bridgeport] == [_alert_id(_EQ_GREEN)]


@pytest.mark.asyncio
async def test_gps_filter_rejects_unparseable_coordinates():
    session = StubSession(_full_responses())
    with pytest.raises(ProviderError, match="invalid GPS") as excinfo:
        await GDACSProvider().async_fetch(
            session,
            {CONF_GPS_LOC: "not-a-coordinate"},
            _ALL_LEVELS,
            cap_content_cache=CAPContentCache(),
        )
    # The configured value is redacted in diagnostics; the message that lands
    # next to it must not repeat it.
    assert "not-a-coordinate" not in str(excinfo.value)


@pytest.mark.asyncio
async def test_gps_filter_fails_loud_when_no_alert_has_geometry():
    """Every alert losing its polygon means the geometry host is down, not that
    the user's location is clear."""
    responses = _full_responses()
    for event in (_EQ_GREEN, _EQ_RED, _TC_ORANGE, _VO_GREEN, _EQ_24H_ONLY):
        responses.pop(_geo_url(event), None)
    session = StubSession(responses)
    with pytest.raises(ProviderError):
        await GDACSProvider().async_fetch(
            session,
            {CONF_GPS_LOC: "50.0,157.0"},
            _ALL_LEVELS,
            cap_content_cache=CAPContentCache(),
        )


@pytest.mark.asyncio
async def test_unset_alert_level_defaults_to_orange():
    """The one GDACS default that narrows: a green floor is 327 events
    worldwide, and a global entry would mint an entity for each."""
    session = StubSession(_full_responses())
    alerts = await GDACSProvider().async_fetch(
        session, {}, {}, cap_content_cache=CAPContentCache()
    )
    assert {a.id for a in alerts} == {_alert_id(_EQ_RED), _alert_id(_TC_ORANGE)}


@pytest.mark.asyncio
async def test_a_dead_index_is_warned_about_once_per_streak(caplog):
    """One warning per failure streak, as ECCC and WMO do for their hosts,
    rather than one per poll for as long as the index is down."""
    responses = _full_responses()
    responses[GDACS_RSS_24H_URL] = (503, "")
    session = StubSession(responses)
    provider = GDACSProvider()

    async def fetch() -> None:
        await provider.async_fetch(
            session, {}, _ALL_LEVELS, cap_content_cache=CAPContentCache()
        )

    def unavailable() -> list[logging.LogRecord]:
        return [r for r in caplog.records if "index unavailable" in r.message]

    with caplog.at_level(logging.WARNING, logger="custom_components.cap_alerts"):
        for _ in range(3):
            await fetch()
        assert len(unavailable()) == 1

        # The streak ends when the index answers; the next outage warns again.
        responses[GDACS_RSS_24H_URL] = _fixture("gdacs_rss_24h.xml")
        await fetch()
        responses[GDACS_RSS_24H_URL] = (503, "")
        await fetch()
        assert len(unavailable()) == 2


# ---------------------------------------------------------------------------
# A failed index (#523)
# ---------------------------------------------------------------------------


class _Polls:
    """One provider polled repeatedly over the same session and cache."""

    def __init__(self, responses: dict[str, Any], monkeypatch) -> None:
        self.session = StubSession(responses)
        self.provider = GDACSProvider()
        self.cache = CAPContentCache()
        self.clock = 1000.0
        monkeypatch.setattr(_gdacs_mod, "monotonic", lambda: self.clock)

    async def poll(
        self,
        *,
        after: timedelta = timedelta(minutes=5),
        options: dict[str, Any] | None = None,
    ) -> set[str]:
        self.clock += after.total_seconds()
        alerts = await self.provider.async_fetch(
            self.session,  # type: ignore[arg-type]
            {},
            {} if options is None else options,
            cap_content_cache=self.cache,
        )
        return {a.id for a in alerts}


_ORANGE_UP = {_alert_id(_EQ_RED), _alert_id(_TC_ORANGE)}


@pytest.mark.asyncio
async def test_a_failed_current_index_does_not_end_its_alerts(monkeypatch):
    """The polls of 2026-12-14: the current-events index answers, is reset,
    answers. Its alerts have no ``expires``, so absent from the middle poll
    they would end and be issued again."""
    responses = _full_responses()
    live = responses[GDACS_RSS_CURRENT_URL]
    responses[GDACS_RSS_CURRENT_URL] = [live, (503, ""), live]
    polls = _Polls(responses, monkeypatch)
    assert [await polls.poll() for _ in range(3)] == [_ORANGE_UP] * 3


@pytest.mark.asyncio
async def test_a_failed_24h_index_does_not_end_its_alerts(monkeypatch):
    responses = _full_responses()
    responses[GDACS_RSS_24H_URL] = [responses[GDACS_RSS_24H_URL], (503, "")]
    polls = _Polls(responses, monkeypatch)
    first = await polls.poll(options=_ALL_LEVELS)
    assert _alert_id(_EQ_24H_ONLY) in first
    assert await polls.poll(options=_ALL_LEVELS) == first


@pytest.mark.asyncio
async def test_a_malformed_index_is_stood_in_for_too(monkeypatch):
    responses = _full_responses()
    responses[GDACS_RSS_CURRENT_URL] = [responses[GDACS_RSS_CURRENT_URL], "<rss><"]
    polls = _Polls(responses, monkeypatch)
    assert [await polls.poll() for _ in range(2)] == [_ORANGE_UP] * 2


@pytest.mark.asyncio
async def test_the_stand_in_ends_at_its_limit(monkeypatch, caplog):
    responses = _full_responses()
    responses[GDACS_RSS_CURRENT_URL] = [
        responses[GDACS_RSS_CURRENT_URL],
        (503, ""),
        (503, ""),
        (503, ""),
    ]
    polls = _Polls(responses, monkeypatch)
    with caplog.at_level(logging.WARNING, logger="custom_components.cap_alerts"):
        assert await polls.poll() == _ORANGE_UP
        just_inside = GDACS_INDEX_STAND_IN_LIMIT - timedelta(seconds=1)
        assert await polls.poll(after=just_inside) == _ORANGE_UP
        gone = await polls.poll(after=timedelta(seconds=1))
        assert gone < _ORANGE_UP
        assert await polls.poll() == gone
    # One warning per stage of the streak, not one per poll.
    messages = [r.message for r in caplog.records if "index unavailable" in r.message]
    assert len(messages) == 2
    assert "its last read stands in" in messages[0]
    assert "continuing without it" in messages[1]


@pytest.mark.asyncio
async def test_a_good_read_restarts_the_stand_in(monkeypatch):
    """The bound runs from the last read that answered, not the first."""
    responses = _full_responses()
    live = responses[GDACS_RSS_CURRENT_URL]
    responses[GDACS_RSS_CURRENT_URL] = [live, live, (503, "")]
    polls = _Polls(responses, monkeypatch)
    await polls.poll()
    await polls.poll(after=GDACS_INDEX_STAND_IN_LIMIT)
    assert await polls.poll(after=timedelta(minutes=30)) == _ORANGE_UP


@pytest.mark.asyncio
async def test_a_read_under_other_filters_does_not_stand_in(monkeypatch):
    """The kept items passed the filters of the poll that read them. After
    the floor is raised they are not this poll's, whatever their level."""
    responses = _full_responses()
    responses[GDACS_RSS_CURRENT_URL] = [responses[GDACS_RSS_CURRENT_URL], (503, "")]
    polls = _Polls(responses, monkeypatch)
    everything = await polls.poll(options=_ALL_LEVELS)
    raised = await polls.poll(options={CONF_ALERT_LEVEL: "Red"})
    assert raised < everything
    assert _alert_id(_TC_ORANGE) not in raised


@pytest.mark.asyncio
async def test_both_indexes_failing_still_fails_the_poll(monkeypatch):
    """A stand-in for both would be a poll that never fails."""
    responses = _full_responses()
    responses[GDACS_RSS_CURRENT_URL] = [responses[GDACS_RSS_CURRENT_URL], (503, "")]
    responses[GDACS_RSS_24H_URL] = [responses[GDACS_RSS_24H_URL], (503, "")]
    polls = _Polls(responses, monkeypatch)
    await polls.poll()
    with pytest.raises(ProviderError, match="no index available"):
        await polls.poll()


def test_gps_filter_fails_loud_on_point_only_geometry():
    """A point is not an area. Guarding on ``geometry`` alone let a feed that
    published only points pass the check and then filter every alert away in
    silence; the guard asks for polygons, which is what the filter tests."""
    points = [CAPAlert(id="p", geometry={"type": "Point", "coordinates": [1.0, 2.0]})]
    with pytest.raises(ProviderError, match="carry no polygons"):
        GDACSProvider._filter_by_polygon(points, "2.0,1.0")
