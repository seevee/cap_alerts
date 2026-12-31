"""The NWS provider in local mode: alerts by radius, coordinates never sent (#316).

In local mode a GPS or tracker entry asks ``alerts/active?zone=`` about the
zones around an offset position (``providers/nws_offset.py``), with the list
calculated by ``providers/nws_matching.py``, and places each alert in the
reply against the true position here. These tests run the provider's whole
poll against a stand-in for the service and hold it to three things:

* what it returns is what placing every alert in the country would return,
  so asking about fewer zones loses nothing;
* nothing it sends depends on where the position is within the lock record's
  hold: not the zones, not the number of requests, and not whether the
  cancellation lookup is made;
* when it cannot run, it fails. It never falls back to ``point=``.

The zones are a lattice of half-degree squares over 36 to 44 north and 80 to
68 west, each one a forecast zone and a county. At 40 north a square is 56 km
tall and 43 km wide.
"""

from __future__ import annotations

import json
import random
import threading
from datetime import timedelta
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from custom_components.cap_alerts.providers import ProviderError
from custom_components.cap_alerts.providers import nws as _nws_mod
from custom_components.cap_alerts.providers.nws import LocalZones, NWSProvider
from custom_components.cap_alerts.providers.nws_matching import (
    REQUEST_LIMIT,
    nearby_zones,
    place_alerts,
    request_codes,
)
from custom_components.cap_alerts.providers.nws_offset import (
    MIN_HOLD_KM,
    SLACK_KM,
    LockStore,
    displaced,
    grid_point,
)
from custom_components.cap_alerts.providers.nws_zones import ZoneSet, haversine_km
from tests.test_nws_matching import _lattice

_ZONES_URL = "https://api.weather.gov/zones"
_HOME = (40.25, -74.25)
_TRACKER = {"tracker_entity": "device_tracker.someone", "gps_loc": "40.25,-74.25"}
_FIXED = {"gps_loc": "40.25,-74.25"}
_LOCAL = {"local_zones": True, "radius_km": 100.0, "hysteresis_pct": 50.0}


@pytest.fixture(scope="module")
def lattice() -> ZoneSet:
    """16 by 24 squares over 36 to 44 north, 80 to 68 west: 768 zones."""
    return _lattice(36.0, -80.0, 16, 24, "NY")


def _number(lat: float, lon: float) -> int:
    """The number of the lattice square a position is in."""
    return int((lat - 36.0) / 0.5) * 24 + int((lon + 80.0) / 0.5)


def _alert(
    tracking: int,
    squares: list[int],
    *,
    msg_type: str = "Alert",
    polygon: list[list[float]] | None = None,
    status: str = "Actual",
    expires: str = "2099-01-01T00:00:00+00:00",
) -> dict[str, Any]:
    """An alert for some lattice squares, by zone, or by polygon when given.

    Identity keys on the VTEC event, not the action, so a cancellation lands
    on the ID of the warning it ends.
    """
    action = {"Alert": "NEW", "Update": "CON", "Cancel": "CAN"}[msg_type]
    codes = [f"NYZ{square:03d}" for square in squares]
    return {
        "geometry": {"type": "Polygon", "coordinates": [polygon]} if polygon else None,
        "properties": {
            "id": f"https://api.weather.gov/alerts/urn:oid:{tracking:04d}.{action}",
            "event": "Severe Thunderstorm Warning",
            "messageType": msg_type,
            "status": status,
            "severity": "Severe",
            "expires": expires,
            "affectedZones": [f"{_ZONES_URL}/forecast/{code}" for code in codes],
            "geocode": {"UGC": codes},
            "parameters": {
                "VTEC": [
                    f"/O.{action}.KOKX.SV.W.{tracking:04d}.260414T1947Z-260414T2045Z/"
                ]
            },
        },
    }


def _everywhere() -> list[dict[str, Any]]:
    """One alert for each lattice square, numbered as the square is."""
    return [_alert(square, [square]) for square in range(16 * 24)]


class _NWS:
    """Stands in for ``_fetch_page``: answers ``zone=`` the way the service does."""

    def __init__(
        self,
        active: list[dict[str, Any]],
        cancel: list[dict[str, Any]] | None = None,
        *,
        longest: int | None = None,
        status: int | None = None,
        page: int | None = None,
    ) -> None:
        self.active = active
        self.cancel = cancel or []
        self.longest = longest  # a longer zone list is answered with HTTP 500
        self.status = status  # every request is answered with this status
        self.page = page  # features per page, to exercise pagination
        self.urls: list[str] = []

    async def __call__(
        self, _session: Any, url: str, *, user_agent: str | None = None
    ) -> dict[str, Any]:
        self.urls.append(url)
        query = parse_qs(urlparse(url).query)
        if self.status is not None:
            raise _nws_mod._StatusError(self.status)
        asked = query["zone"][0].split(",")
        if self.longest is not None and len(asked) > self.longest:
            raise _nws_mod._StatusError(500)
        pool = self.cancel if "message_type" in query else self.active
        found = [
            alert
            for alert in pool
            if set(alert["properties"]["geocode"]["UGC"]) & set(asked)
        ]
        reply: dict[str, Any] = {"type": "FeatureCollection", "features": found}
        if "message_type" in query:
            # ``alerts`` links to a next page whenever the reply holds
            # anything, and that page is empty (seen live, 2026-11-24).
            if "cursor" in query:
                reply["features"] = []
            elif found:
                reply["pagination"] = {"next": f"{url}&cursor=next"}
            return reply
        if self.page is not None:
            start = int(query.get("cursor", ["0"])[0])
            reply["features"] = found[start : start + self.page]
            if start + self.page < len(found):
                base = url.split("&cursor=")[0]
                reply["pagination"] = {"next": f"{base}&cursor={start + self.page}"}
        return reply

    def asked(self, *, cancel: bool = False) -> list[list[str]]:
        """The zone list of each request made, of one kind."""
        return [
            parse_qs(urlparse(url).query)["zone"][0].split(",")
            for url in self.urls
            if ("message_type=cancel" in url) is cancel and "cursor=" not in url
        ]

    def shape(self) -> list[tuple[str, tuple[str, ...]]]:
        """What the service saw, without the time of asking."""
        seen = []
        for url in self.urls:
            query = parse_qs(urlparse(url).query)
            kind = "cancel" if "message_type" in query else "active"
            seen.append((kind, tuple(query["zone"][0].split(","))))
        return seen


def _provider(zones: ZoneSet, seed: int = 316, **store: Any) -> NWSProvider:
    provider = NWSProvider()

    async def supply() -> ZoneSet:
        return zones

    provider.local = LocalZones(
        zones=supply, locks=LockStore(rng=random.Random(seed), **store)
    )
    return provider


async def _poll(
    provider: NWSProvider,
    service: _NWS,
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
) -> list[Any]:
    monkeypatch.setattr(provider, "_fetch_page", service)
    return await provider.async_fetch(None, config or _TRACKER, options or _LOCAL)


def _at(lat: float, lon: float, *, tracker: bool = True) -> dict[str, Any]:
    config = {"gps_loc": f"{lat},{lon}"}
    if tracker:
        config["tracker_entity"] = "device_tracker.someone"
    return config


def _events(alerts: list[Any]) -> set[str]:
    """The VTEC tracking numbers of what was returned, as the squares' numbers."""
    return {alert.parameters["VTEC"][0].split(".")[5] for alert in alerts}


def _placed_here(zones: ZoneSet, pool: list[dict[str, Any]], lat: float, lon: float):
    """What placing every alert there is would give: the answer to match."""
    return {
        where.feature["properties"]["parameters"]["VTEC"][0].split(".")[5]
        for where in place_alerts(zones, pool, lat, lon, 100.0)
    }


# ---------------------------------------------------------------------------
# What it returns
# ---------------------------------------------------------------------------


async def test_it_returns_every_alert_within_the_radius_and_none_beyond(
    lattice, monkeypatch
):
    """The reply holds alerts for a much wider area than the radius, because
    the request is made around another centre. Those returned are the ones
    within 100 km of the true position: the same set that placing every alert
    in the country gives."""
    pool = _everywhere()
    service = _NWS(pool)

    alerts = await _poll(_provider(lattice), service, monkeypatch)

    assert _events(alerts) == _placed_here(lattice, pool, *_HOME)
    assert f"{_number(*_HOME):04d}" in _events(alerts)
    # Far more came back than was kept, and far less than there is.
    asked = {code for part in service.asked() for code in part}
    replied = [a for a in pool if set(a["properties"]["geocode"]["UGC"]) & asked]
    assert len(alerts) < len(replied) < len(pool)
    for alert in alerts:
        square = int(alert.parameters["VTEC"][0].split(".")[5])
        south, west = 36.0 + 0.5 * (square // 24), -80.0 + 0.5 * (square % 24)
        nearest = haversine_km(
            _HOME[0],
            _HOME[1],
            min(max(_HOME[0], south), south + 0.5),
            min(max(_HOME[1], west), west + 0.5),
        )
        assert nearest <= 100.0 * 1.02


async def test_a_polygon_alert_is_placed_by_its_polygon(lattice, monkeypatch):
    """A warning drawn over one corner of a far zone is beyond the radius
    even though it names a zone, and one drawn nearby is within it."""
    here = _number(*_HOME)
    near = _alert(1, [here], polygon=[[-74.3, 40.2], [-74.2, 40.2], [-74.2, 40.3]])
    far = _alert(2, [here], polygon=[[-79.9, 36.1], [-79.8, 36.1], [-79.8, 36.2]])

    alerts = await _poll(_provider(lattice), _NWS([near, far]), monkeypatch)

    assert _events(alerts) == {"0001"}


@given(
    lat=st.floats(37.5, 42.5),
    lon=st.floats(-78.0, -70.0),
    seed=st.integers(0, 10_000),
    tracker=st.booleans(),
)
@settings(max_examples=40, suppress_health_check=[HealthCheck.function_scoped_fixture])
async def test_wherever_the_position_is_nothing_within_the_radius_is_lost(
    lattice, lat, lon, seed, tracker
):
    """The property the mode rests on, through the provider: for any position
    and any offset drawn, the provider returns exactly what placing every
    alert in the country returns."""
    pool = _everywhere()
    provider = _provider(lattice, seed)
    provider._fetch_page = _NWS(pool)  # type: ignore[method-assign]

    alerts = await provider.async_fetch(None, _at(lat, lon, tracker=tracker), _LOCAL)

    assert _events(alerts) == _placed_here(lattice, pool, lat, lon)


@pytest.mark.parametrize(
    "damage",
    [
        {"parameters": {"VTEC": {"a": 1}}},
        {"parameters": {"VTEC": [7]}},
        {"parameters": ["VTEC"]},
        {"parameters": {}, "id": 7},
        {"expires": 7},
    ],
)
async def test_a_damaged_record_beyond_the_radius_does_not_fail_the_poll(
    lattice, monkeypatch, damage
):
    """The reply covers hundreds of zones, most of them beyond the radius.
    A record there that cannot even be identified is not this entry's, and
    the alerts that are still arrive."""
    here = _number(*_HOME)
    east = _number(40.25, -72.65)  # 135 km east: asked about, and out of range
    far = _alert(2, [east])
    far["properties"].update(damage)
    first, second = _NWS([_alert(1, [here]), far]), _NWS([far, _alert(1, [here])])

    provider = _provider(lattice)
    alerts = await _poll(provider, first, monkeypatch)
    again = await _poll(_provider(lattice), second, monkeypatch)
    # And on the next poll, when what the area held is carried over.
    later = await _poll(provider, _NWS([_alert(1, [here])]), monkeypatch)

    assert _events(alerts) == _events(again) == _events(later) == {"0001"}
    for service in (first, second):
        assert f"NYZ{east:03d}" in {code for part in service.asked() for code in part}


async def test_test_messages_are_dropped_in_local_mode_as_in_any_other(
    lattice, monkeypatch
):
    here = _number(*_HOME)
    pool = [_alert(1, [here]), _alert(2, [here], status="Test")]

    alerts = await _poll(_provider(lattice), _NWS(pool), monkeypatch)

    assert _events(alerts) == {"0001"}


async def test_an_entry_configured_by_zone_is_not_affected_by_the_option(
    lattice, monkeypatch
):
    service = _NWS([_alert(1, [5])])

    alerts = await _poll(
        _provider(lattice), service, monkeypatch, config={"zone_id": "NYZ005"}
    )

    assert _events(alerts) == {"0001"}
    assert service.asked() == [["NYZ005"]]


async def test_with_the_option_off_the_entry_asks_by_point_as_before(
    lattice, monkeypatch
):
    asked = []

    async def page(_session, url, *, user_agent=None):
        asked.append(url)
        return {"type": "FeatureCollection", "features": []}

    provider = _provider(lattice)
    monkeypatch.setattr(provider, "_fetch_page", page)
    await provider.async_fetch(None, _TRACKER, {"local_zones": False})

    assert asked == [f"{_nws_mod.NWS_API_BASE}?point=40.25,-74.25"]


# ---------------------------------------------------------------------------
# How far each alert is, for the entities
# ---------------------------------------------------------------------------


def _by_event(provider: NWSProvider, alerts: list[Any]) -> dict[str, float | None]:
    """The placement table, keyed by the squares' numbers as ``_events`` is."""
    assert provider.placement is not None
    return {
        alert.parameters["VTEC"][0].split(".")[5]: provider.placement[alert.id]
        for alert in alerts
    }


async def test_each_alert_returned_has_its_distance_from_the_position(
    lattice, monkeypatch
):
    """0 for the alert that applies at the position, and for the others the
    distance to the nearest edge of what they cover, to a tenth of a
    kilometre and never beyond the radius."""
    provider = _provider(lattice)
    assert provider.placement is None  # nothing is known before a poll
    assert provider.places_alerts is True

    alerts = await _poll(provider, _NWS(_everywhere()), monkeypatch)

    placed = _by_event(provider, alerts)
    here = f"{_number(*_HOME):04d}"
    assert placed[here] == 0.0
    assert set(provider.placement) == {alert.id for alert in alerts}
    others = [distance for event, distance in placed.items() if event != here]
    assert others
    for distance in others:
        assert distance is not None
        assert 0.0 < distance <= 100.0 * 1.02
        assert round(distance, 1) == distance
    # The square next door starts a quarter of a degree of longitude away.
    east = f"{_number(*_HOME) + 1:04d}"
    assert placed[east] == pytest.approx(haversine_km(*_HOME, 40.25, -74.0), abs=0.3)


async def test_an_alert_that_cannot_be_placed_has_no_distance(lattice, monkeypatch):
    here = _number(*_HOME)
    newer = _alert(3, [here])
    newer["properties"]["affectedZones"] = [f"{_ZONES_URL}/forecast/NYZ999"]
    provider = _provider(lattice)

    alerts = await _poll(provider, _NWS([newer, _alert(1, [here])]), monkeypatch)

    assert _by_event(provider, alerts) == {"0003": None, "0001": 0.0}


async def test_an_event_in_two_parts_is_as_near_as_its_nearest_part(
    lattice, monkeypatch
):
    """One warning published as two records, one for the square the position
    is in and one for a square to the east. It is one alert, and it applies
    at the position."""
    here = _number(*_HOME)
    parts = [_alert(5, [here + 2]), _alert(5, [here])]
    parts[0]["properties"]["id"] += ".east"

    for order in (parts, parts[::-1]):
        provider = _provider(lattice)
        alerts = await _poll(provider, _NWS(order), monkeypatch)
        assert set(_by_event(provider, alerts).values()) == {0.0}


def _statement(tracking: int, squares: list[int]) -> dict[str, Any]:
    """A product without VTEC, as a Special Weather Statement is. The
    provider gives such a product an ID of its own after the reply is read,
    so that a re-issue keeps one entity."""
    record = _alert(tracking, squares)
    record["properties"]["event"] = "Special Weather Statement"
    record["properties"]["parameters"] = {"AWIPSidentifier": ["SPSOKX"]}
    record["properties"]["sent"] = f"2026-04-14T19:{tracking % 60:02d}:00+00:00"
    return record


async def test_a_product_without_vtec_keeps_its_distance(lattice, monkeypatch):
    """Two statements, one for the square the position is in and one for a
    square to the east, the second issued twice. Each is placed where it is,
    under the ID the entry holds it by."""
    here = _number(*_HOME)
    records = [
        _statement(1, [here]),
        _statement(2, [here + 2]),
        _statement(3, [here + 2]),
    ]
    provider = _provider(lattice)

    alerts = await _poll(provider, _NWS(records), monkeypatch)

    assert len(alerts) == 2  # the re-issue is one alert
    assert set(provider.placement) == {alert.id for alert in alerts}
    placed = {
        alert.geocodes["UGC"][0]: provider.placement[alert.id] for alert in alerts
    }
    assert placed[f"NYZ{here:03d}"] == 0.0
    assert placed[f"NYZ{here + 2:03d}"] == pytest.approx(
        haversine_km(*_HOME, 40.25, -73.5), abs=0.3
    )


async def test_a_warning_a_few_metres_away_is_not_rounded_into_the_position(
    lattice, monkeypatch
):
    """A warning drawn as a polygon whose edge is about 25 metres from the
    position. It does not apply there, and its distance says so."""
    here = _number(*_HOME)
    box = [[-74.2, 40.2], [-74.1, 40.2], [-74.1, 40.3], [-74.2, 40.3], [-74.2, 40.2]]
    provider = _provider(lattice)

    await _poll(
        provider,
        _NWS([_alert(1, [here], polygon=box)]),
        monkeypatch,
        config=_at(40.25, -74.2003),
    )

    assert list(provider.placement.values()) == [0.1]


async def test_an_event_with_a_part_that_cannot_be_placed_may_be_here(
    lattice, monkeypatch
):
    """One warning in two records: one for a square to the east, one naming
    a zone the dataset does not have. The second may be for the position, so
    the event is not reported as 40 km away."""
    here = _number(*_HOME)
    parts = [_alert(5, [here + 2]), _alert(5, [here])]
    parts[0]["properties"]["id"] += ".east"
    parts[1]["properties"]["affectedZones"] = [f"{_ZONES_URL}/forecast/NYZ999"]

    for order in (parts, parts[::-1]):
        provider = _provider(lattice)
        alerts = await _poll(provider, _NWS(order), monkeypatch)
        assert set(_by_event(provider, alerts).values()) == {None}

    # A third part, for the square the position is in, settles it.
    for order in (parts + [_alert(5, [here])], [_alert(5, [here])] + parts):
        order[order.index(_alert(5, [here]))]["properties"]["id"] += ".here"
        provider = _provider(lattice)
        alerts = await _poll(provider, _NWS(order), monkeypatch)
        assert set(_by_event(provider, alerts).values()) == {0.0}


async def test_the_distances_follow_the_position(lattice, monkeypatch):
    here = _number(*_HOME)
    provider = _provider(lattice)
    service = _NWS([_alert(1, [here])])

    await _poll(provider, service, monkeypatch)
    assert list(provider.placement.values()) == [0.0]
    moved = await _poll(
        provider, service, monkeypatch, config=_at(*displaced(*_HOME, 60.0, 90.0))
    )

    (distance,) = _by_event(provider, moved).values()
    assert distance == pytest.approx(60.0 - haversine_km(*_HOME, 40.25, -74.0), abs=1.0)


async def test_an_alert_gone_from_the_reply_keeps_the_place_it_last_had(
    lattice, monkeypatch
):
    """The store may hold an alert for a while after the feed drops it. Its
    entity must not lose its distance, nor be counted as at the position
    when it was nearby."""
    east = _number(40.25, -73.1)
    provider = _provider(lattice)
    first = await _poll(provider, _NWS([_alert(east, [east])]), monkeypatch)
    before = dict(provider.placement)
    assert next(iter(before.values())) > 0

    assert await _poll(provider, _NWS([]), monkeypatch) == []

    assert provider.placement == before
    assert first[0].id in provider.placement


async def test_a_position_that_wanders_does_not_rewrite_every_distance(
    lattice, monkeypatch
):
    """A phone lying still reports a position that moves by tens of metres.
    A distance already reported is kept until it has changed by half a
    kilometre. Whether an alert applies at the position is never held."""
    east = _number(40.25, -73.1)
    provider = _provider(lattice)
    service = _NWS([_alert(east, [east])])
    await _poll(provider, service, monkeypatch)
    (reported,) = provider.placement.values()

    for metres in (30, 80, 250, 400):
        nudged = displaced(*_HOME, metres / 1000.0, 90.0)
        await _poll(provider, service, monkeypatch, config=_at(*nudged))
        assert list(provider.placement.values()) == [reported]

    await _poll(
        provider, service, monkeypatch, config=_at(*displaced(*_HOME, 0.7, 90.0))
    )
    (moved,) = provider.placement.values()
    assert moved == pytest.approx(reported - 0.7, abs=0.15)

    # Into the alert's own square, a few metres past its edge: at once.
    inside = (40.25, -73.4999)
    await _poll(provider, service, monkeypatch, config=_at(*inside))
    assert list(provider.placement.values()) == [0.0]
    # And out again, past the band within which a zone still counts.
    await _poll(provider, service, monkeypatch, config=_at(40.25, -73.53))
    (out,) = provider.placement.values()
    assert out == pytest.approx(2.5, abs=0.5)


async def test_crossing_a_warning_s_edge_is_reported_at_once_both_ways(
    lattice, monkeypatch
):
    """A warning drawn as a polygon, and a position 300 metres outside it,
    then inside, then 300 metres outside again. The steps are smaller than
    the half kilometre a distance is held for; being inside or outside is
    not a distance, and is never held."""
    here = _number(*_HOME)
    box = [[-74.2, 40.2], [-74.1, 40.2], [-74.1, 40.3], [-74.2, 40.3], [-74.2, 40.2]]
    provider = _provider(lattice)
    service = _NWS([_alert(1, [here], polygon=box)])
    outside, inside = _at(40.25, -74.2035), _at(40.25, -74.19)

    seen = []
    for position in (outside, inside, outside, inside):
        await _poll(provider, service, monkeypatch, config=position)
        seen.append(next(iter(provider.placement.values())))

    assert seen[1] == seen[3] == 0.0
    assert seen[0] == seen[2] == pytest.approx(0.3, abs=0.1)


async def test_nothing_is_placed_out_of_coverage_or_with_the_mode_off(
    lattice, monkeypatch
):
    provider = _provider(lattice)

    await _poll(provider, _NWS(_everywhere()), monkeypatch, config=_at(10.0, -30.0))
    assert provider.placement == {}

    async def page(_session, _url, *, user_agent=None):
        return {"type": "FeatureCollection", "features": []}

    monkeypatch.setattr(provider, "_fetch_page", page)
    await provider.async_fetch(None, _TRACKER, {"local_zones": False})
    assert provider.placement is None
    assert NWSProvider().places_alerts is False


# ---------------------------------------------------------------------------
# What it sends
# ---------------------------------------------------------------------------


async def test_the_request_is_the_one_calculated_from_the_lock_record(
    lattice, monkeypatch
):
    """The zones asked about are those around the record's apparent centre,
    out to the radius plus the largest offset and the hold. No request is
    made by point and none carries a coordinate."""
    provider = _provider(lattice)
    service = _NWS(_everywhere())

    await _poll(provider, service, monkeypatch)

    assert provider.local is not None
    lock = provider.local.locks.lock_for(
        *_HOME,
        radius_km=100.0,
        hysteresis_pct=50.0,
        today=1,
        min_hold_km=MIN_HOLD_KM,
    )
    assert haversine_km(*_HOME, *lock.centre) > 24.0
    expected = request_codes(lattice, *lock.centre, lock.request_radius_km(100.0))
    assert [code for part in service.asked() for code in part] == expected
    for url in service.urls:
        assert "point" not in url
        assert "40.25" not in url
        assert "74.25" not in url
        assert set(parse_qs(urlparse(url).query)) <= {"zone", "message_type", "start"}


async def test_a_tracker_s_request_holds_until_the_hold_is_left(lattice, monkeypatch):
    """Radius 100 km at 50%: the request made at the first position serves
    every position within 50 km of it, and is recalculated beyond that."""
    provider = _provider(lattice)
    service = _NWS(_everywhere())

    await _poll(provider, service, monkeypatch)
    first = service.shape()
    for distance, bearing in ((10.0, 0.0), (30.0, 120.0), (49.0, 250.0)):
        service.urls.clear()
        await _poll(
            provider,
            service,
            monkeypatch,
            config=_at(*displaced(*_HOME, distance, bearing)),
        )
        assert [seen for seen in service.shape() if seen[0] == "active"] == first

    service.urls.clear()
    await _poll(
        provider, service, monkeypatch, config=_at(*displaced(*_HOME, 80.0, 90.0))
    )
    assert [seen for seen in service.shape() if seen[0] == "active"] != first


async def test_a_fixed_location_has_no_hold_and_a_tracker_never_less_than_the_minimum(
    lattice, monkeypatch
):
    """A fixed location does not move, so the hysteresis is not applied to
    it and the request reaches no farther than it must. A tracker's record
    holds for the hysteresis, and for 8 km when that would be less."""
    fixed, tracker, slow = (_provider(lattice, seed) for seed in (1, 2, 3))

    await _poll(fixed, _NWS([]), monkeypatch, config=_FIXED)
    await _poll(tracker, _NWS([]), monkeypatch)
    await _poll(slow, _NWS([]), monkeypatch, options={**_LOCAL, "hysteresis_pct": 1.0})

    def record(provider: NWSProvider, pct: float, minimum: float):
        assert provider.local is not None
        assert len(provider.local.locks) == 1
        return provider.local.locks.lock_for(
            *_HOME, radius_km=100.0, hysteresis_pct=pct, today=1, min_hold_km=minimum
        )

    assert record(fixed, 0.0, 0.0).hold_km == 0.0
    assert record(tracker, 50.0, MIN_HOLD_KM).hold_km == 50.0
    assert record(slow, 1.0, MIN_HOLD_KM).hold_km == MIN_HOLD_KM
    for provider in (fixed, tracker, slow):
        assert provider.local is not None
        assert len(provider.local.locks) == 1  # looking did not make another


@pytest.mark.parametrize("radius", [20_000.0, 25_000, 1e9, float("inf")])
async def test_a_radius_beyond_the_whole_earth_is_the_whole_earth(
    lattice, monkeypatch, radius
):
    """The radius has no upper limit. No two places are farther apart than
    20,000 km, so a wider one reaches nothing more: it must not fail the
    entry, and it returns every alert there is."""
    pool = _everywhere()
    service = _NWS(pool)

    alerts = await _poll(
        _provider(lattice),
        service,
        monkeypatch,
        options={**_LOCAL, "radius_km": radius},
    )

    assert len(alerts) == len(pool)


async def test_the_default_radius_is_none_and_the_default_hysteresis_50_percent(
    lattice, monkeypatch
):
    """With no radius set the entry asks as widely as the offset needs and
    no wider, and a tracker is held for the minimum distance, since half of
    nothing is nothing. With a radius set and no hysteresis, half of it."""
    provider = _provider(lattice)
    service = _NWS([])

    await _poll(provider, service, monkeypatch, options={"local_zones": True})

    assert provider.local is not None
    lock = provider.local.locks.lock_for(
        *_HOME,
        radius_km=0.0,
        hysteresis_pct=50.0,
        today=1,
        min_hold_km=MIN_HOLD_KM,
    )
    assert lock.hold_km == MIN_HOLD_KM
    assert len(provider.local.locks) == 1
    asked = sorted(code for part in service.asked() for code in part)
    assert asked == request_codes(lattice, *lock.centre, lock.request_radius_km(0.0))

    wider = _provider(lattice)
    await _poll(
        wider,
        _NWS([]),
        monkeypatch,
        options={"local_zones": True, "radius_km": 100.0},
    )
    assert wider.local is not None
    held = wider.local.locks.lock_for(
        *_HOME,
        radius_km=100.0,
        hysteresis_pct=50.0,
        today=1,
        min_hold_km=MIN_HOLD_KM,
    )
    assert held.hold_km == 50.0


def _shared(zones: ZoneSet, store: LockStore, owner: str, **more: Any) -> NWSProvider:
    """A provider that uses the installation's records under its own name."""
    provider = NWSProvider()

    async def supply() -> ZoneSet:
        return zones

    provider.local = LocalZones(zones=supply, locks=store, owner=owner, **more)
    return provider


async def test_two_trackers_in_one_place_ask_about_the_same_zones(lattice, monkeypatch):
    """One set of records for the installation: the second device in the
    house draws nothing and sends the list the first sends. Each drawing for
    itself would show two centres for one house."""
    store = LockStore(rng=random.Random(11))
    asked = []
    for owner in ("phone-a", "phone-b"):
        service = _NWS([])
        await _poll(_shared(lattice, store, owner), service, monkeypatch)
        asked.append(service.asked())
    assert asked[0] == asked[1] and asked[0]
    assert len(store) == 1
    assert sorted(store.as_dict()["in_force"]) == ["phone-a", "phone-b"]


async def test_each_poll_tells_the_records_its_radius_and_its_setting(
    lattice, monkeypatch
):
    """The radius can be changed without a reload, so it is passed on every
    poll. A 400 km entry has polled; a record the other entry then draws
    somewhere new comes from the wider range, and suits both. And with
    remembering off for the only entry, only the record in force is kept."""
    store = LockStore(rng=random.Random(21))
    wide = {"local_zones": True, "radius_km": 400.0}
    await _poll(_shared(lattice, store, "wide"), _NWS([]), monkeypatch, options=wide)
    elsewhere = _at(*displaced(*_HOME, 300.0, 0.0))
    await _poll(
        _shared(lattice, store, "narrow"), _NWS([]), monkeypatch, config=elsewhere
    )
    assert [row[5] for row in store.as_dict()["records"]] == [140.0, 140.0]

    alone = LockStore(rng=random.Random(22))
    forgetful = _shared(lattice, alone, "phone", remember=False)
    for km in (0.0, 150.0, 300.0):
        await _poll(
            forgetful, _NWS([]), monkeypatch, config=_at(*displaced(*_HOME, km, 0.0))
        )
    assert len(alone) == 1


async def test_a_record_is_seeded_on_each_fixed_point_before_the_poll_draws(
    lattice, monkeypatch
):
    """The tracker is 30 km from the home when local mode is first used. The
    home has a record already, so the tracker asks through it, and every
    later arrival at the house ends on the same one."""
    store = LockStore(rng=random.Random(12))
    away = displaced(*_HOME, 30.0, 45.0)
    provider = _shared(lattice, store, "phone", fixed_points=lambda: [_HOME])
    service = _NWS([])

    await _poll(provider, service, monkeypatch, config=_at(*away))

    stored = store.as_dict()
    assert [row[:2] for row in stored["records"]] == [list(grid_point(*_HOME))]
    assert stored["seeded"] == [0] and stored["in_force"] == {"phone": 0}
    lock = store.lock_for(
        *_HOME, radius_km=0.0, hysteresis_pct=50.0, today=1, min_hold_km=MIN_HOLD_KM
    )
    asked = sorted(code for part in service.asked() for code in part)
    assert asked == request_codes(lattice, *lock.centre, lock.request_radius_km(100.0))


async def test_fixed_points_that_cannot_be_read_do_not_stop_the_poll(
    lattice, monkeypatch
):
    def broken() -> list[tuple[float, float]]:
        raise RuntimeError("the state machine is not ready")

    for supplied in (broken, lambda: None, lambda: [("x", None), (float("nan"), 0.0)]):
        store = LockStore(rng=random.Random(13))
        provider = _shared(lattice, store, "phone", fixed_points=supplied)
        service = _NWS([])
        await _poll(provider, service, monkeypatch)
        assert service.asked() and len(store) == 1


async def test_a_fixed_location_reaches_the_record_seeded_beside_it(
    lattice, monkeypatch
):
    """The home set in Home Assistant is 300 m from the coordinates typed
    into the entry. The entry asks through the home's record and draws
    none of its own."""
    store = LockStore(rng=random.Random(14))
    home = displaced(*_HOME, 0.3, 200.0)
    provider = _shared(lattice, store, "home-entry", fixed_points=lambda: [home, _HOME])
    service = _NWS([])

    await _poll(provider, service, monkeypatch, config=_at(*_HOME, tracker=False))

    assert len(store) == 1
    (row,) = store.as_dict()["records"]
    assert row[:2] == list(grid_point(*home))


async def test_with_no_radius_set_it_returns_what_applies_at_the_position_only(
    lattice, monkeypatch
):
    """The default. An alert on the position's own square is delivered, and
    one on the square beside it is not, though the reply holds both: the
    request is made around another centre and reaches well past either. This
    is what ``point=`` returns."""
    pool = _everywhere()
    service = _NWS(pool)
    here = f"{_number(*_HOME):04d}"
    beside = f"{_number(_HOME[0], _HOME[1] + 0.5):04d}"

    alerts = await _poll(
        _provider(lattice), service, monkeypatch, options={"local_zones": True}
    )

    assert _events(alerts) == {here}
    asked = {code for part in service.asked() for code in part}
    replied = {
        a["properties"]["parameters"]["VTEC"][0].split(".")[5]
        for a in pool
        if set(a["properties"]["geocode"]["UGC"]) & asked
    }
    assert {here, beside} <= replied
    assert _events(alerts) == {
        where.feature["properties"]["parameters"]["VTEC"][0].split(".")[5]
        for where in place_alerts(lattice, pool, *_HOME, 0.0)
    }


async def test_a_long_list_is_asked_in_parts_and_an_alert_in_two_is_returned_once(
    lattice, monkeypatch
):
    """At a radius of 250 km the request names more zones than one request
    may. An alert naming a zone in each part comes back twice."""
    provider = _provider(lattice)
    options = {**_LOCAL, "radius_km": 250.0}
    service = _NWS([])
    await _poll(provider, service, monkeypatch, options=options)
    parts = service.asked()
    assert len(parts) > 1
    assert all(len(part) <= REQUEST_LIMIT for part in parts)

    here = _number(*_HOME)
    spanning = _alert(7, [here])
    spanning["properties"]["geocode"]["UGC"] += [parts[0][0], parts[-1][-1]]
    service = _NWS([spanning])
    alerts = await _poll(provider, service, monkeypatch, options=options)

    assert len(service.asked()) == len(parts)
    assert len(alerts) == 1


async def test_a_reply_in_pages_is_read_to_the_end(lattice, monkeypatch):
    pool = _everywhere()
    whole = await _poll(_provider(lattice), _NWS(pool), monkeypatch)
    service = _NWS(pool, page=20)

    paged = await _poll(_provider(lattice), service, monkeypatch)

    assert _events(paged) == _events(whole)
    assert any("cursor=" in url for url in service.urls)


# ---------------------------------------------------------------------------
# A list the service refuses as too long
# ---------------------------------------------------------------------------


async def test_a_list_refused_with_http_500_is_asked_again_in_halves(
    lattice, monkeypatch
):
    """NWS answered a request naming 426 zones and failed on one naming 462.
    If its limit falls below the 300 asked here, the list is halved until it
    is accepted, and nothing is lost."""
    pool = _everywhere()
    options = {**_LOCAL, "radius_km": 250.0}
    whole = await _poll(_provider(lattice), _NWS(pool), monkeypatch, options=options)
    service = _NWS(pool, longest=100)
    provider = _provider(lattice)

    alerts = await _poll(provider, service, monkeypatch, options=options)

    assert _events(alerts) == _events(whole)
    assert len(alerts) == len(whole)
    answered = [part for part in service.asked() if len(part) <= 100]
    assert {code for part in answered for code in part} == {
        code for part in service.asked() for code in part
    }

    # The list was halved twice. The shorter length is the one that worked,
    # and the next poll asks at it with no request refused.
    service.urls.clear()
    again = await _poll(provider, service, monkeypatch, options=options)

    assert _events(again) == _events(whole)
    assert max(len(part) for part in service.asked()) <= 100


async def test_the_length_that_was_accepted_is_used_for_a_day_and_then_forgotten(
    lattice, monkeypatch
):
    """Without the memory the entry would send, on every poll, one request
    it knows will fail. With no end to it, one passing failure would double
    the entry's requests until a restart."""
    options = {**_LOCAL, "radius_km": 250.0}
    provider = _provider(lattice)
    refusing = _NWS(_everywhere(), longest=200)
    first = await _poll(provider, refusing, monkeypatch, options=options)
    assert max(len(part) for part in refusing.asked()) > 200  # it was refused once

    refusing.urls.clear()
    second = await _poll(provider, refusing, monkeypatch, options=options)

    assert _events(second) == _events(first)
    assert max(len(part) for part in refusing.asked()) <= 200  # and not again
    assert {code for part in refusing.asked() for code in part} == set(
        request_codes(
            lattice,
            *provider.local.locks.lock_for(
                *_HOME,
                radius_km=250.0,
                hysteresis_pct=50.0,
                today=1,
                min_hold_km=MIN_HOLD_KM,
            ).centre,
            250.0 + 87.5 + 125.0 + SLACK_KM,
        )
    )

    # A day later the full length is tried again.
    assert provider._limit_until is not None
    provider._limit_until -= _nws_mod._HALVING_REMEMBERED
    accepting = _NWS(_everywhere())
    third = await _poll(provider, accepting, monkeypatch, options=options)

    assert _events(third) == _events(first)
    assert max(len(part) for part in accepting.asked()) > 200
    assert provider._limit == REQUEST_LIMIT


async def test_a_failure_that_halving_does_not_cure_teaches_nothing(
    lattice, monkeypatch
):
    provider = _provider(lattice)

    with pytest.raises(ProviderError):
        await _poll(provider, _NWS([], longest=0), monkeypatch)

    assert provider._limit == REQUEST_LIMIT
    assert provider._limit_until is None


async def test_a_short_list_that_fails_is_a_failure_and_is_not_halved(
    lattice, monkeypatch
):
    """Below 50 zones a 500 is the service failing. Halving would only
    multiply the requests made during an outage."""
    service = _NWS([], longest=0)
    provider = _provider(lattice)

    with pytest.raises(ProviderError, match="NWS API returned 500"):
        await _poll(provider, service, monkeypatch)

    lengths = [len(part) for part in service.asked()]
    assert lengths[-1] <= 50
    # One request for the list, then the first half of each halving.
    assert lengths == sorted(lengths, reverse=True)
    assert len(lengths) <= 4


@pytest.mark.parametrize("status", [400, 403, 429, 502, 503])
async def test_any_other_status_fails_at_once(lattice, monkeypatch, status):
    service = _NWS([], status=status)

    with pytest.raises(ProviderError, match=f"NWS API returned {status}"):
        await _poll(_provider(lattice), service, monkeypatch)

    assert len(service.urls) == 1


# ---------------------------------------------------------------------------
# Cancellations
# ---------------------------------------------------------------------------


async def test_a_cancelled_alert_is_ended_and_the_lookup_asks_about_the_same_zones(
    lattice, monkeypatch
):
    here = _number(*_HOME)
    provider = _provider(lattice)
    await _poll(provider, _NWS([_alert(1, [here])]), monkeypatch)

    service = _NWS([], cancel=[_alert(1, [here], msg_type="Cancel")])
    alerts = await _poll(provider, service, monkeypatch)

    assert [alert.msg_type for alert in alerts] == ["Cancel"]
    assert service.asked(cancel=True) == service.asked()
    for url in service.urls:
        assert "point" not in url


async def test_the_lookup_reads_one_page_as_the_lookup_by_point_always_has(
    lattice, monkeypatch
):
    """The service links to a next page with every cancellation reply that
    holds anything, and the page is empty. Following it would add a request
    to every list, on every poll, for nothing."""
    here = _number(*_HOME)
    provider = _provider(lattice)
    await _poll(provider, _NWS([_alert(1, [here])]), monkeypatch)

    service = _NWS([], cancel=[_alert(1, [here], msg_type="Cancel")])
    alerts = await _poll(provider, service, monkeypatch)

    assert [alert.msg_type for alert in alerts] == ["Cancel"]
    assert [url for url in service.urls if "cursor=" in url] == []
    assert len(service.urls) == 2  # the active alerts, and one lookup


async def test_a_lookup_asked_in_halves_reads_one_page_of_each(lattice, monkeypatch):
    here = _number(*_HOME)
    provider = _provider(lattice)
    await _poll(provider, _NWS([_alert(1, [here])]), monkeypatch)

    service = _NWS([], cancel=[_alert(1, [here], msg_type="Cancel")], longest=60)
    alerts = await _poll(provider, service, monkeypatch)

    assert [alert.msg_type for alert in alerts] == ["Cancel"]
    lookups = service.asked(cancel=True)
    assert len(lookups[0]) > 60  # refused, and so asked again in halves
    assert len(lookups) > 2
    assert [url for url in service.urls if "cursor=" in url] == []


@pytest.mark.parametrize("features", [None, "x", 7, {"a": 1}])
async def test_a_lookup_reply_with_no_list_of_alerts_ends_nothing_and_fails_nothing(
    lattice, monkeypatch, features
):
    here = _number(*_HOME)
    provider = _provider(lattice)
    await _poll(provider, _NWS([_alert(1, [here])]), monkeypatch)
    service = _NWS([_alert(1, [here])])

    async def page(_session, url, *, user_agent=None):
        if "message_type=cancel" in url:
            return {"type": "FeatureCollection", "features": features}
        return await service(_session, url, user_agent=user_agent)

    monkeypatch.setattr(provider, "_fetch_page", page)
    alerts = await provider.async_fetch(None, _TRACKER, _LOCAL)

    assert _events(alerts) == {"0001"}


async def test_the_lookup_is_made_for_the_area_whether_or_not_an_alert_is_in_range(
    lattice, monkeypatch
):
    """Which alerts are within the radius depends on the position. A lookup
    made only when one is would tell NWS, poll by poll, whether the position
    is within the radius of the alerts it knows about. So two trackers under
    one lock record, one within range of the only alert and one not, must
    look the same to the service on every poll."""
    east = _number(40.25, -73.1)  # about 97 km east of the first position
    assert f"{east:04d}" in _placed_here(lattice, [_alert(east, [east])], *_HOME)
    away = displaced(*_HOME, 45.0, 270.0)  # within the hold, out of range
    assert not _placed_here(lattice, [_alert(east, [east])], *away)

    seen = []
    for position in (_HOME, away):
        provider = _provider(lattice, seed=5)
        # Both take up the record made at the first position.
        assert provider.local is not None
        provider.local.locks.lock_for(
            *_HOME,
            radius_km=100.0,
            hysteresis_pct=50.0,
            today=1,
            min_hold_km=MIN_HOLD_KM,
        )
        service = _NWS([_alert(east, [east])])
        returned = []
        for _ in range(3):
            alerts = await _poll(provider, service, monkeypatch, config=_at(*position))
            returned.append(len(alerts))
        seen.append((service.shape(), returned))

    assert seen[0][1] == [1, 1, 1]
    assert seen[1][1] == [0, 0, 0]
    assert seen[0][0] == seen[1][0]
    assert [kind for kind, _zones in seen[0][0]].count("cancel") == 2


async def test_no_lookup_is_made_while_the_area_has_had_no_alert(lattice, monkeypatch):
    provider = _provider(lattice)
    service = _NWS([])

    for _ in range(3):
        await _poll(provider, service, monkeypatch)

    assert service.asked(cancel=True) == []
    assert len(service.asked()) == 3


async def test_an_alert_left_behind_by_the_tracker_is_not_ended_a_second_time(
    lattice, monkeypatch
):
    """The tracker moves out of range of a warning that is still running. The
    store drops it then. When NWS later cancels the warning, no cancellation
    is returned for it: that would end an alert the store no longer holds."""
    east = _number(40.25, -73.1)
    away = _at(*displaced(*_HOME, 45.0, 270.0))
    provider = _provider(lattice)
    warning = _alert(east, [east])
    assert len(await _poll(provider, _NWS([warning]), monkeypatch)) == 1

    # Still running, now out of range; cancelled over part of its area.
    partial = _NWS([warning], cancel=[_alert(east, [east], msg_type="Cancel")])
    assert await _poll(provider, partial, monkeypatch, config=away) == []
    # Then gone from the active set, with its cancellation published.
    ended = _NWS([], cancel=[_alert(east, [east], msg_type="Cancel")])
    assert await _poll(provider, ended, monkeypatch, config=away) == []
    assert len(ended.asked(cancel=True)) == 1  # it was looked for, and not ours


async def test_an_alert_that_ends_while_in_range_is_ended_after_the_tracker_moves(
    lattice, monkeypatch
):
    """The other case: the warning vanishes from the active set in the poll
    the tracker moves away. It was ours when it ended, so its cancellation
    is returned."""
    east = _number(40.25, -73.1)
    provider = _provider(lattice)
    assert len(await _poll(provider, _NWS([_alert(east, [east])]), monkeypatch)) == 1

    ended = _NWS([], cancel=[_alert(east, [east], msg_type="Cancel")])
    alerts = await _poll(
        provider, ended, monkeypatch, config=_at(*displaced(*_HOME, 45.0, 270.0))
    )

    assert [alert.msg_type for alert in alerts] == ["Cancel"]


async def test_in_range_an_alert_s_life_is_what_it_is_for_an_entry_by_zone(
    lattice, monkeypatch
):
    """An alert within the radius is tracked, dropped and ended exactly as
    the same alert is for an entry configured with its zone. Here the warning
    is re-sent as a test message, which is dropped while it stays eligible
    for its cancellation, and is then cancelled."""
    here = _number(*_HOME)
    polls = [
        _NWS([_alert(1, [here])]),
        _NWS([_alert(1, [here], msg_type="Update", status="Test")]),
        _NWS([], cancel=[_alert(1, [here], msg_type="Cancel")]),
        _NWS([], cancel=[_alert(1, [here], msg_type="Cancel")]),
    ]
    local, by_zone = _provider(lattice), NWSProvider()
    seen = []
    for provider, config in (
        (local, _TRACKER),
        (by_zone, {"zone_id": f"NYZ{here:03d}"}),
    ):
        seen.append(
            [
                [
                    alert.msg_type
                    for alert in await _poll(provider, poll, monkeypatch, config)
                ]
                for poll in polls
            ]
        )

    assert seen[0] == seen[1] == [["Alert"], [], ["Cancel"], []]


async def test_a_failed_lookup_does_not_fail_the_poll(lattice, monkeypatch):
    here = _number(*_HOME)
    provider = _provider(lattice)
    await _poll(provider, _NWS([_alert(1, [here])]), monkeypatch)

    class _NoCancels(_NWS):
        async def __call__(self, _session, url, *, user_agent=None):
            if "message_type=cancel" in url:
                self.urls.append(url)
                raise _nws_mod._StatusError(503)
            return await super().__call__(_session, url, user_agent=user_agent)

    alerts = await _poll(provider, _NoCancels([_alert(1, [here])]), monkeypatch)

    assert _events(alerts) == {"0001"}


async def test_a_lookup_that_failed_is_made_again_on_the_next_poll(
    lattice, monkeypatch
):
    """The warning has gone from the active set and the lookup for its
    cancellation fails. The area still has an alert that may be cancelled, so
    the lookup is made again, and the cancellation is returned then."""
    here = _number(*_HOME)
    provider = _provider(lattice)
    await _poll(provider, _NWS([_alert(1, [here])]), monkeypatch)

    down = _NWS([])
    down.cancel = None  # type: ignore[assignment]

    async def failing(_session, url, *, user_agent=None):
        if "message_type=cancel" in url:
            down.urls.append(url)
            raise _nws_mod._StatusError(503)
        return await _NWS.__call__(down, _session, url, user_agent=user_agent)

    monkeypatch.setattr(provider, "_fetch_page", failing)
    assert await provider.async_fetch(None, _TRACKER, _LOCAL) == []
    assert len(down.asked(cancel=True)) == 1

    back = _NWS([], cancel=[_alert(1, [here], msg_type="Cancel")])
    alerts = await _poll(provider, back, monkeypatch)

    assert [alert.msg_type for alert in alerts] == ["Cancel"]


# ---------------------------------------------------------------------------
# When it cannot run
# ---------------------------------------------------------------------------


async def test_without_zone_data_it_fails_and_sends_nothing(monkeypatch):
    """The option is on and the host has supplied nothing to run it with.
    Falling back to ``point=`` would send the coordinates."""
    provider = NWSProvider()
    service = _NWS([])

    with pytest.raises(ProviderError, match="no zone data"):
        await _poll(provider, service, monkeypatch)

    assert service.urls == []


async def test_a_dataset_that_cannot_be_loaded_fails_the_poll_and_sends_nothing(
    monkeypatch,
):
    async def missing() -> ZoneSet:
        raise ProviderError("NWS zone data missing: nothing at the path")

    provider = NWSProvider()
    provider.local = LocalZones(zones=missing, locks=LockStore())
    service = _NWS([])

    with pytest.raises(ProviderError, match="zone data missing"):
        await _poll(provider, service, monkeypatch)

    assert service.urls == []


@pytest.mark.parametrize(
    ("config", "options", "message"),
    [
        ({"gps_loc": "somewhere"}, _LOCAL, "position could not be read"),
        ({"gps_loc": "40.25"}, _LOCAL, "position could not be read"),
        ({"gps_loc": "nan,-74.25"}, _LOCAL, "is not usable"),
        ({"gps_loc": "91.5,-74.25"}, _LOCAL, "is not usable"),
        ({"gps_loc": "40.25,-974.25"}, _LOCAL, "is not usable"),
        (_TRACKER, {**_LOCAL, "radius_km": "100"}, "radius_km is not a usable number"),
        (_TRACKER, {**_LOCAL, "radius_km": True}, "radius_km is not a usable number"),
        (_TRACKER, {**_LOCAL, "radius_km": None}, "radius_km is not a usable number"),
        (_TRACKER, {**_LOCAL, "radius_km": -1.0}, "is not usable"),
        (_TRACKER, {**_LOCAL, "radius_km": 10**400}, "radius_km is not a usable"),
        (_TRACKER, {**_LOCAL, "hysteresis_pct": -(10**400)}, "hysteresis_pct is not"),
        (_TRACKER, {**_LOCAL, "radius_km": float("nan")}, "is not usable"),
        (_TRACKER, {**_LOCAL, "hysteresis_pct": 101.0}, "is not usable"),
        (
            _TRACKER,
            {**_LOCAL, "hysteresis_pct": [50]},
            "hysteresis_pct is not a usable number",
        ),
    ],
)
async def test_an_unusable_position_or_setting_fails_without_repeating_it(
    lattice, monkeypatch, config, options, message
):
    """The message is kept as the entry's last failure and lands in
    diagnostics, so it names what was wrong and never the value."""
    service = _NWS([])

    with pytest.raises(ProviderError, match=message) as refused:
        await _poll(_provider(lattice), service, monkeypatch, config, options)

    assert service.urls == []
    for value in ("74.25", "40.25", "91.5", "974", "somewhere", "101", "inf", "nan,"):
        assert value not in str(refused.value)
    assert str(refused.value) in {
        "NWS local mode: the position could not be read",
        "NWS local mode: the position, radius or hysteresis is not usable",
        "NWS local mode: radius_km is not a usable number",
        "NWS local mode: hysteresis_pct is not a usable number",
    }
    assert refused.value.__cause__ is None
    assert refused.value.__suppress_context__ or refused.value.__context__ is None


async def test_out_of_coverage_there_are_no_alerts_and_that_is_not_a_failure(
    lattice, monkeypatch
):
    """Mid-ocean or abroad is an ordinary place for a tracker to be. Nothing
    is asked, nothing is returned, and the entry stays available. This is
    also how an entry starts after a restart away from coverage."""
    service = _NWS(_everywhere())
    provider = _provider(lattice)

    for _ in range(3):
        assert (
            await _poll(provider, service, monkeypatch, config=_at(10.0, -30.0)) == []
        )

    assert service.urls == []


async def test_a_tracker_that_travels_out_of_coverage_never_fails_a_poll(
    lattice, monkeypatch
):
    """The request reaches farther than the radius does, so on the way out
    the last alert has gone out of range before the last zone has gone out
    of reach. No poll on the way finds alerts held and no zone to ask."""
    service = _NWS(_everywhere())
    provider = _provider(lattice)
    counts = []
    for step in range(60):
        position = _at(40.25, -74.25 + 0.4 * step)  # east, 34 km at a time
        counts.append(len(await _poll(provider, service, monkeypatch, config=position)))

    assert counts[0] > 0
    assert counts[-1] == 0
    ended = counts.index(0)
    assert all(count == 0 for count in counts[ended:])  # and none came back


def _active(service: _NWS) -> list[tuple[str, tuple[str, ...]]]:
    return [seen for seen in service.shape() if seen[0] == "active"]


async def test_a_jump_out_of_coverage_is_answered_for_the_last_place_believed(
    lattice, monkeypatch
):
    """A tracker reports a place it is not at, far outside coverage, while
    the entry holds alerts. Taking it at its word would end them all and
    raise them again on its return. Failing the polls would keep them and
    miss anything new. So the entry goes on asking and answering for the
    last position it believed: the same request as before the step, the
    same alerts, and a warning issued at home in the meantime arrives."""
    here = _number(*_HOME)
    service = _NWS(_everywhere())
    provider = _provider(lattice)
    before = _events(await _poll(provider, service, monkeypatch))
    asked = _active(service)
    assert before

    for _ in range(3):
        service.urls.clear()
        alerts = await _poll(provider, service, monkeypatch, config=_at(0.0, 0.0))
        assert _events(alerts) == before
        assert _active(service) == asked

    service.active = [*service.active, _alert(777, [here])]
    alerts = await _poll(provider, service, monkeypatch, config=_at(0.0, 0.0))
    assert _events(alerts) == before | {"0777"}
    # No lock record was made for the place the tracker was not at.
    assert provider.local is not None
    assert len(provider.local.locks) == 1


async def test_a_position_that_stays_out_of_coverage_is_believed_after_a_quarter_hour(
    lattice, monkeypatch
):
    """A flight, with the phone off until landing, is the same single step.
    Once the position has stayed away for fifteen minutes it is believed:
    the alerts end, nothing more is asked, and no poll has failed on the
    way. A later step out of coverage is treated the same again."""
    service = _NWS(_everywhere())
    provider = _provider(lattice)
    held = len(await _poll(provider, service, monkeypatch))
    abroad = _at(10.0, -30.0)
    assert len(await _poll(provider, service, monkeypatch, config=abroad)) == held
    assert provider._left_at is not None

    provider._left_at -= _nws_mod._OUT_OF_REACH_HOLD - timedelta(seconds=30)
    assert len(await _poll(provider, service, monkeypatch, config=abroad)) == held
    provider._left_at -= timedelta(seconds=31)
    service.urls.clear()
    for _ in range(3):
        assert await _poll(provider, service, monkeypatch, config=abroad) == []
    assert service.urls == []

    assert len(await _poll(provider, service, monkeypatch)) == held  # home again
    assert len(await _poll(provider, service, monkeypatch, config=abroad)) == held


async def test_when_the_alerts_held_end_there_is_nothing_left_to_hold(
    lattice, monkeypatch
):
    """The hold is for the alerts. If they end during it, the position is
    out of coverage with nothing held, and that is an ordinary poll."""
    here = _number(*_HOME)
    provider = _provider(lattice)
    assert len(await _poll(provider, _NWS([_alert(1, [here])]), monkeypatch)) == 1
    quiet = _NWS([])

    assert await _poll(provider, quiet, monkeypatch, config=_at(0.0, 0.0)) == []
    assert len(_active(quiet)) == 1  # asked once more for home, and it was over
    quiet.urls.clear()
    assert await _poll(provider, quiet, monkeypatch, config=_at(0.0, 0.0)) == []
    assert quiet.urls == []


async def test_a_jump_out_of_coverage_draws_nothing_with_remembering_off(
    lattice, monkeypatch
):
    """With remembering off the store holds one record. A record made for
    the place the tracker was not at would have replaced the one for home,
    and home would have been drawn again on the tracker's return."""
    service = _NWS(_everywhere())
    provider = _provider(lattice, remember=False)
    await _poll(provider, service, monkeypatch)
    asked = _active(service)

    for position in (_at(0.0, 0.0), _at(*_HOME), _at(0.0, 0.0), _at(*_HOME)):
        service.urls.clear()
        await _poll(provider, service, monkeypatch, config=position)
        assert _active(service) == asked


@pytest.mark.parametrize("km", [160, 400])
async def test_a_jump_inside_coverage_is_an_ordinary_poll(lattice, monkeypatch, km):
    """A phone switched off for two days and switched on 160 km away.
    Nothing is held and nothing waits: that poll returns the alerts of the
    new place, a tornado warning there included."""
    pool = _everywhere()
    service = _NWS(pool)
    provider = _provider(lattice)
    await _poll(provider, service, monkeypatch)
    there = displaced(*_HOME, float(km), 250.0)
    warning = _alert(888, [_number(*there)])
    service.active = [*pool, warning]

    alerts = await _poll(provider, service, monkeypatch, config=_at(*there))

    assert _events(alerts) == _placed_here(lattice, service.active, *there)
    assert "0888" in _events(alerts)
    assert provider._left_at is None


@pytest.mark.parametrize("features", [None, "x", 7, {"a": 1}])
async def test_a_reply_with_no_list_of_alerts_fails_the_poll_as_a_provider_error(
    lattice, monkeypatch, features
):
    """Not read as "no alerts", which the store would take for their end,
    and not left to raise whatever iterating it raises."""

    async def page(_session, _url, *, user_agent=None):
        return {"type": "FeatureCollection", "features": features}

    provider = _provider(lattice)
    monkeypatch.setattr(provider, "_fetch_page", page)

    with pytest.raises(ProviderError, match="no list of alerts"):
        await provider.async_fetch(None, _TRACKER, _LOCAL)


@pytest.mark.parametrize("pagination", [None, "x", 7, ["next"], {"next": 7}, {}])
async def test_a_reply_whose_link_to_a_next_page_is_not_one_is_read_as_the_last(
    lattice, monkeypatch, pagination
):
    here = _number(*_HOME)
    asked = []

    async def page(_session, url, *, user_agent=None):
        asked.append(url)
        return {
            "type": "FeatureCollection",
            "features": [_alert(1, [here])],
            "pagination": pagination,
        }

    provider = _provider(lattice)
    monkeypatch.setattr(provider, "_fetch_page", page)
    alerts = await provider.async_fetch(None, _TRACKER, _LOCAL)

    assert _events(alerts) == {"0001"}
    assert len(asked) == 1


def _in_range_and_damaged() -> list[dict[str, Any]]:
    """Records placed here by their zone, damaged where the parser or the
    stages after it look."""
    here = _number(*_HOME)
    damaged = []
    for index, damage in enumerate(
        (
            {"parameters": 7},
            {"geocode": 7},
            {"event": ["Tornado Warning"]},
            {"senderName": {"a": 1}},
            {"sent": 7},
            {"expires": []},
        )
    ):
        record = _alert(900 + index, [here])
        record["properties"].update(damage)
        damaged.append(record)
    return damaged


_DAMAGED = [
    {
        "properties": {
            "id": "urn:oid:no-event",
            "affectedZones": ["https://api.weather.gov/zones/forecast/ZZZ997"],
        }
    },
    {
        "properties": {
            "event": "Flood Warning",
            "affectedZones": ["https://api.weather.gov/zones/forecast/ZZZ998"],
        }
    },
    {"properties": {"id": " ", "event": "Flood Warning"}},
    {"properties": 7},
    {"properties": None, "geometry": None},
    {"geometry": {"type": "Polygon", "coordinates": "x"}},
    {"properties": {"id": 7, "affectedZones": 7, "geocode": 7, "parameters": 7}},
    {"properties": {"parameters": {"VTEC": {"a": 1}}, "geocode": {"UGC": None}}},
    {
        "properties": {
            "id": "x",
            "affectedZones": ["https://api.weather.gov/zones/forecast/ZZZ999"],
            "sent": 7,
            "expires": [],
            "geocode": [],
        }
    },
]


async def test_records_that_cannot_be_read_are_set_aside_and_reported_once(
    lattice, monkeypatch, caplog
):
    """A record that cannot be placed anywhere is kept as possibly here, so
    it reaches the parser. The reply covers hundreds of zones: one such
    record in it must not cost the entry every alert it can read. It is
    said once, and again only after a poll without one."""
    here = _number(*_HOME)
    good = [_alert(1, [here]), _alert(2, [here])]
    provider = _provider(lattice)

    def warnings() -> int:
        return sum(
            "could not be read" in record.getMessage() for record in caplog.records
        )

    for _ in range(3):
        alerts = await _poll(provider, _NWS([]), monkeypatch)
        service = _NWS(good)
        service.active = [good[0], *_DAMAGED, *_in_range_and_damaged(), good[1]]

        async def page(_session, url, *, user_agent=None, service=service):
            service.urls.append(url)
            pool = [] if "message_type" in url else service.active
            return {"type": "FeatureCollection", "features": pool}

        monkeypatch.setattr(provider, "_fetch_page", page)
        before = warnings()
        alerts = await provider.async_fetch(None, _TRACKER, _LOCAL)
        again = await provider.async_fetch(None, _TRACKER, _LOCAL)

        assert _events(alerts) == _events(again) == {"0001", "0002"}
        assert warnings() == before + 1  # once for the two polls, not twice


async def test_an_alert_for_a_zone_the_dataset_does_not_have_is_still_shown(
    lattice, monkeypatch, caplog
):
    """The other side of setting damage aside: a whole alert that cannot be
    placed, because its zone is newer than the dataset, may be for here. It
    is returned, and it is not reported as unreadable."""
    here = _number(*_HOME)
    newer = _alert(3, [here])
    newer["properties"]["affectedZones"] = [f"{_ZONES_URL}/forecast/NYZ999"]

    alerts = await _poll(_provider(lattice), _NWS([newer]), monkeypatch)

    assert _events(alerts) == {"0003"}
    assert "could not be read" not in caplog.text


async def test_a_cancellation_that_cannot_be_read_does_not_stop_one_that_can(
    lattice, monkeypatch
):
    here = _number(*_HOME)
    provider = _provider(lattice)
    await _poll(provider, _NWS([_alert(1, [here])]), monkeypatch)

    async def page(_session, url, *, user_agent=None):
        if "message_type=cancel" in url:
            found = [*_DAMAGED, 7, None, _alert(1, [here], msg_type="Cancel")]
            return {"type": "FeatureCollection", "features": found}
        return {"type": "FeatureCollection", "features": []}

    monkeypatch.setattr(provider, "_fetch_page", page)
    alerts = await provider.async_fetch(None, _TRACKER, _LOCAL)

    assert [alert.msg_type for alert in alerts] == ["Cancel"]


async def test_the_zone_lookups_do_not_run_on_the_event_loop(lattice, monkeypatch):
    """At a wide radius they take longer than the loop should wait."""
    where: list[bool] = []

    def recording(real):
        def call(*args, **kwargs):
            where.append(threading.current_thread() is threading.main_thread())
            return real(*args, **kwargs)

        return call

    monkeypatch.setattr(_nws_mod, "nearby_zones", recording(nearby_zones))
    monkeypatch.setattr(_nws_mod, "request_codes", recording(request_codes))
    monkeypatch.setattr(_nws_mod, "place_alerts", recording(place_alerts))

    await _poll(_provider(lattice), _NWS(_everywhere()), monkeypatch)

    assert where == [False, False, False]


# ---------------------------------------------------------------------------
# What the diagnostics download is told
# ---------------------------------------------------------------------------


def _plain(state: Any) -> bool:
    """Whether a value holds nothing a place could be worked out from: whole
    numbers, yes or no, nothing, and one of four fixed words."""
    words = {"not_polled", "in_coverage", "held_at_last_believed", "out_of_coverage"}
    if isinstance(state, dict):
        return all(
            isinstance(key, str) and _plain(value) for key, value in state.items()
        )
    return state is None or isinstance(state, (bool, int)) or state in words


async def test_local_mode_reports_what_its_last_poll_did_in_counts(
    lattice, monkeypatch
):
    here = _number(*_HOME)
    unplaced = _alert(900, [here])
    unplaced["properties"]["affectedZones"] = [f"{_ZONES_URL}/forecast/NYZ999"]
    broken = _alert(901, [here])
    broken["properties"]["expires"] = ["not", "a", "time"]
    broken["properties"]["headline"] = ["not", "text"]
    provider = _provider(lattice)

    assert NWSProvider().local_state is None  # not in local mode
    before = provider.local_state
    assert before["position"] == "not_polled"
    assert before["alerts_placed"] is None and before["zone_lists"] == 0
    assert before["alerts_in_area_asked"] is False

    service = _NWS([*_everywhere(), unplaced, broken])
    await _poll(provider, service, monkeypatch)

    state = provider.local_state
    assert state["position"] == "in_coverage"
    assert state["zone_lists"] == len(_active(service)) > 0
    assert state["lists_shortened"] is False
    assert state["lock_records"] == 1
    assert state["unreadable_records"] == 1
    # Whether, and not how many: active alerts are public, so the number in
    # the area asked about says roughly where that area is.
    assert state["alerts_placed"] == {
        "at_position": True,
        "nearby": True,
        "unplaced": True,
    }
    assert state["alerts_in_area_asked"] is True
    assert _plain(state) and _plain(before)


@pytest.mark.parametrize(
    ("placement", "said"),
    [
        ({}, (False, False, False)),
        ({"a": 0.0, "b": 0.0}, (True, False, False)),
        ({"a": 12.5, "b": 3.0}, (False, True, False)),
        ({"a": None, "b": None}, (False, False, True)),
        ({"a": 0.0, "b": 3.0, "c": None}, (True, True, True)),
    ],
    ids=["none held", "at the position", "nearby", "not placed", "one of each"],
)
def test_where_alerts_were_placed_is_said_and_not_counted(lattice, placement, said):
    """An alert with no distance is neither at the position nor nearby."""
    provider = _provider(lattice)
    provider.placement = placement

    placed = provider.local_state["alerts_placed"]
    assert tuple(placed) == ("at_position", "nearby", "unplaced")
    assert all(isinstance(value, bool) for value in placed.values())
    assert tuple(placed.values()) == said


async def test_local_mode_reports_where_the_position_stood(lattice, monkeypatch):
    """In coverage, held at the last place believed during a jump out of
    it, and out of coverage once the jump is believed. A word each time, and
    never the place."""
    service = _NWS(_everywhere())
    provider = _provider(lattice)
    abroad = _at(10.0, -30.0)

    await _poll(provider, service, monkeypatch)
    lists = provider.local_state["zone_lists"]
    await _poll(provider, service, monkeypatch, config=abroad)
    held = provider.local_state
    assert (held["position"], held["zone_lists"]) == ("held_at_last_believed", lists)

    provider._left_at -= _nws_mod._OUT_OF_REACH_HOLD
    await _poll(provider, service, monkeypatch, config=abroad)
    gone = provider.local_state
    assert (gone["position"], gone["zone_lists"]) == ("out_of_coverage", 0)
    assert gone["lock_records"] == 1  # none was made for the place abroad
    assert _plain(held) and _plain(gone)


async def test_a_list_nws_would_not_take_shows_in_what_is_reported(
    lattice, monkeypatch
):
    provider = _provider(lattice)
    service = _NWS(_everywhere(), longest=120)

    await _poll(provider, service, monkeypatch)

    state = provider.local_state
    assert state["lists_shortened"] is True
    assert _plain(state)
    # Whether, and not how long: the length NWS took is half that of the
    # list it refused, which is the number of zones asked about.
    assert set(state) == {
        "position",
        "zone_lists",
        "unreadable_records",
        "lists_shortened",
        "alerts_in_area_asked",
        "alerts_placed",
        "lock_records",
    }


# -- The segments of one event (#463) --


def _segment(tracking: int, square: int, text: str, ends: str) -> dict[str, Any]:
    """One segment of event ``tracking``: its own record, zone, text and end,
    and the event's VTEC, so it shares the event's ID with the others."""
    record = _alert(tracking, [square])
    properties = record["properties"]
    properties["id"] += f".{square}"
    properties["description"] = text
    properties["ends"] = ends
    return record


@pytest.mark.parametrize("feed_order", ["here first", "here last"])
async def test_an_event_in_segments_shows_the_text_written_for_the_position(
    lattice, monkeypatch, feed_order
):
    """NWS writes one product in segments with their own zones, text and end.
    The one for the position's zone supplies the content, whichever comes
    last in the feed and however long another runs: another zone's text is
    the wrong text. The other segment is kept in ``segments``, with its own
    distance."""
    here = _number(*_HOME)
    parts = [
        _segment(5, here, "5 to 10 inches.", "2099-01-01T06:00:00+00:00"),
        _segment(5, here + 2, "2 to 4 inches.", "2099-01-01T14:00:00+00:00"),
    ]
    if feed_order == "here last":
        parts.reverse()
    provider = _provider(lattice)
    alerts = await _poll(provider, _NWS(parts), monkeypatch)

    (alert,) = alerts
    assert alert.description == "5 to 10 inches."
    assert alert.ends == "2099-01-01T06:00:00+00:00"
    assert provider.placement == {alert.id: 0.0}
    distances = {s["description"]: s.get("distance_km") for s in alert.segments}
    assert distances["5 to 10 inches."] == 0.0
    assert distances["2 to 4 inches."] > 0.0


async def test_an_event_only_nearby_shows_its_nearest_segment(lattice, monkeypatch):
    """With no segment at the position, the content is the one for the area
    nearest it, and the alert is as far away as that segment is."""
    here = _number(*_HOME)
    parts = [
        _segment(7, here + 2, "Far segment.", "2099-01-01T20:00:00+00:00"),
        _segment(7, here + 1, "Near segment.", "2099-01-01T06:00:00+00:00"),
    ]
    provider = _provider(lattice)
    alerts = await _poll(provider, _NWS(parts), monkeypatch)

    (alert,) = alerts
    assert alert.description == "Near segment."
    distances = {s["description"]: s["distance_km"] for s in alert.segments}
    assert 0.0 < distances["Near segment."] < distances["Far segment."]
    assert provider.placement == {alert.id: distances["Near segment."]}


@given(
    squares=st.lists(
        st.tuples(st.integers(-3, 3), st.integers(-2, 2)),
        min_size=2,
        max_size=5,
        unique=True,
    ),
    ends=st.lists(st.integers(1, 23), min_size=5, max_size=5),
    shuffle=st.randoms(use_true_random=False),
)
@settings(max_examples=60, deadline=None)
async def test_the_alert_s_distance_is_its_content_segment_s(
    lattice, squares, ends, shuffle
):
    """Whatever the layout and the feed order: the content comes from a
    segment no farther than any other, the alert reports that segment's
    distance, and every segment states its own."""
    base = _number(*_HOME)
    parts = [
        _segment(
            9,
            base + north * 24 + east,
            f"Segment {north},{east}.",
            f"2099-01-01T{hour:02d}:00:00+00:00",
        )
        for (east, north), hour in zip(squares, ends, strict=False)
    ]
    shuffle.shuffle(parts)
    provider = _provider(lattice)
    with pytest.MonkeyPatch.context() as monkeypatch:
        alerts = await _poll(provider, _NWS(parts), monkeypatch)
    if not alerts:  # every segment beyond the radius
        return
    (alert,) = alerts
    if not alert.segments:  # one segment within the radius: nothing merged
        assert provider.placement is not None and alert.id in provider.placement
        return
    distances = {s["description"]: s["distance_km"] for s in alert.segments}
    assert len(distances) == len(alert.segments)
    assert distances[alert.description] == min(distances.values())
    assert provider.placement == {alert.id: distances[alert.description]}


async def test_a_segment_that_cannot_be_placed_never_supplies_the_text_but_keeps_the_distance_open(
    lattice, monkeypatch
):
    """A segment naming a zone the dataset does not have (one NWS added after
    the dataset was published) cannot be placed. It may be for the position,
    so the alert's distance stays unknown, as for any event with such a part.
    The text is still the nearest segment that could be placed: it is written
    for a zone known to be close, which an unknown one is not."""
    here = _number(*_HOME)
    near = _segment(7, here + 1, "Near segment.", "2099-01-01T06:00:00+00:00")
    stale = _segment(7, here + 1, "Unknown zone.", "2099-01-01T20:00:00+00:00")
    stale["properties"]["id"] += ".stale"
    stale["properties"]["affectedZones"] = [f"{_ZONES_URL}/forecast/NYZ999"]
    provider = _provider(lattice)
    alerts = await _poll(provider, _NWS([stale, near]), monkeypatch)

    (alert,) = alerts
    assert alert.description == "Near segment."
    segments = {s["description"]: s for s in alert.segments}
    assert segments["Near segment."]["distance_km"] > 0.0
    assert "distance_km" not in segments["Unknown zone."]
    assert provider.placement == {alert.id: None}


@pytest.mark.parametrize("action", ["CAN", "UPG"])
@pytest.mark.parametrize("cancelled_last", [True, False])
async def test_a_warning_cancelled_here_and_running_nearby_is_nearby(
    lattice, monkeypatch, action, cancelled_last
):
    """NWS ends a warning for some of its zones and keeps the message that says
    so listed for hours beside the one that carries on. The alert is made of
    the second alone, and so is where it is: for an entry in a cancelled zone
    it is no longer at the position."""
    here = _number(*_HOME)
    ends = "2099-01-01T06:00:00+00:00"
    over, on = _segment(5, here, "Over.", ends), _segment(5, here + 2, "On.", ends)
    vtec = over["properties"]["parameters"]["VTEC"]
    vtec[0] = vtec[0].replace("/O.NEW.", f"/O.{action}.")
    provider = _provider(lattice)
    feed = [on, over] if cancelled_last else [over, on]

    alerts = await _poll(provider, _NWS(feed), monkeypatch)

    (alert,) = alerts
    assert alert.description == "On."
    assert provider.placement[alert.id] == pytest.approx(63.7, abs=0.5)


async def test_a_test_message_says_nothing_of_where_the_warning_is(
    lattice, monkeypatch
):
    """It is dropped before the merge, even with the event number of a warning
    that is running, and its zones are not the warning's."""
    here = _number(*_HOME)
    ends = "2099-01-01T06:00:00+00:00"
    drill, real = _segment(5, here, "Test.", ends), _segment(5, here + 2, "On.", ends)
    drill["properties"]["status"] = "Test"
    provider = _provider(lattice)

    alerts = await _poll(provider, _NWS([drill, real]), monkeypatch)

    (alert,) = alerts
    assert alert.description == "On."
    assert provider.placement[alert.id] == pytest.approx(63.7, abs=0.5)


# ---------------------------------------------------------------------------
# What crosses a restart: where each alert was placed (#430)
# ---------------------------------------------------------------------------


async def test_the_places_are_saved_and_taken_back(lattice, monkeypatch):
    here = _number(*_HOME)
    unplaced = _alert(3, [here])
    unplaced["properties"]["affectedZones"] = [f"{_ZONES_URL}/forecast/NYZ999"]
    before = _provider(lattice)
    records = [_alert(1, [here]), _alert(2, [here + 1]), unplaced]
    await _poll(before, _NWS(records), monkeypatch)
    assert sorted(map(str, before.placement.values())) == ["0.0", "21.2", "None"]

    saved = json.loads(json.dumps(before.export_state()))
    after = _provider(lattice)
    after.restore_state(saved)

    assert after.placement == before.placement
    assert after._tracked == before._tracked
    assert after.export_state() == saved


def test_there_is_nothing_to_save_before_a_poll_or_outside_local_mode(lattice):
    assert _provider(lattice).export_state() == {}
    assert NWSProvider().export_state() == {}


def test_places_saved_in_local_mode_are_not_taken_back_outside_it():
    """The option was turned off across the restart."""
    provider = NWSProvider()

    provider.restore_state({"placed": {"a": {"km": 3.0, "expires": ""}}})

    assert provider.placement is None
    assert provider._tracked == {}


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"placed": None},
        {"placed": ["a"]},
        {"placed": "a"},
        {"placed": {}},
        {"placed": {"a": None}},
        {"placed": {"a": 3.0}},
        {"placed": {"a": {}}},
        {"placed": {"a": {"km": 3.0}}},
        {"placed": {"a": {"km": 3.0, "expires": None}}},
        {"placed": {"a": {"km": "3.0", "expires": ""}}},
        {"placed": {"a": {"km": True, "expires": ""}}},
        {"placed": {"a": {"km": -0.1, "expires": ""}}},
        {"placed": {"a": {"km": float("nan"), "expires": ""}}},
        {"placed": {"a": {"km": float("inf"), "expires": ""}}},
        {"placed": {"a": {"km": 10**400, "expires": ""}}},
        {"placed": {"a": {"km": [3.0], "expires": ""}}},
    ],
)
def test_a_saved_place_that_cannot_be_read_is_dropped(lattice, state):
    """The file is on disk and can have been edited or damaged. One place that
    cannot be read costs that place and no other."""
    provider = _provider(lattice)
    provider.restore_state(state)
    assert provider.placement is None

    good = {"km": 5.5, "expires": "2099-01-01T00:00:00+00:00"}
    if isinstance(state.get("placed"), dict):
        provider.restore_state({"placed": {**state["placed"], "good": good}})
        assert provider.placement == {"good": 5.5}
        assert set(provider._tracked) == {"good"}
