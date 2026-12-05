"""The parity check, run against a stand-in for the service (#316).

``scripts/nws_zone_parity.py`` compares the alerts the local mode places at a
point with what ``alerts/active?point=`` returns. It is run by hand against
the live service, so nothing in the suite would notice if a change broke the
comparison itself: a check that always printed MATCH would pass every gate.

Here its ``get()`` is replaced by a stand-in that answers as the service
does, over a small made-up set of zones and alerts. ``point=`` is answered by
strict containment, and ``zone=`` with every alert that names a zone asked
for. The check must then report MATCH where the two agree, MATCH+ where only
the tolerance band adds an alert, and DIFFER when the zone reply is made to
lose an alert that ``point=`` returned.

No network is used. Points are public ones around New York Harbor.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from custom_components.cap_alerts.providers.nws_matching import (
    in_alert_polygon,
    request_codes,
)
from custom_components.cap_alerts.providers.nws_zones import ZoneSet

_ROOT = Path(__file__).parent.parent
_META = {"epsilon_deg": 0.005, "tail_epsilon_deg": 0.02, "tail_states": ["AK"]}
_ZONES_URL = "https://api.weather.gov/zones"

Ring = list[list[float]]


def _square(west: float, south: float, east: float, north: float) -> Ring:
    return [[west, south], [east, south], [east, north], [west, north]]


def _lattice() -> ZoneSet:
    """Half-degree squares over 38 to 45 north, 77 to 71 west, each a
    forecast zone and a county: 336 zones, more than one request carries
    when the radius is wide."""
    records = []
    for row in range(14):
        for column in range(12):
            number = f"{row * 12 + column:03d}"
            west, south = -77.0 + 0.5 * column, 38.0 + 0.5 * row
            ring = _square(west, south, west + 0.5, south + 0.5)
            box = [west, south, west + 0.5, south + 0.5]
            for layer, letter in (("forecast", "Z"), ("county", "C")):
                records.append(
                    {
                        "code": f"NY{letter}{number}",
                        "layer": layer,
                        "bbox": box,
                        "rings": [ring],
                    }
                )
    return ZoneSet.from_json(json.dumps({"meta": _META, "zones": records}))


def _zone_alert(alert_id: str, *codes: str) -> dict[str, Any]:
    urls = [
        f"{_ZONES_URL}/{'county' if code[2] == 'C' else 'forecast'}/{code}"
        for code in codes
    ]
    return {
        "geometry": None,
        "properties": {"id": alert_id, "event": "Zone Product", "affectedZones": urls},
    }


def _polygon_alert(alert_id: str, ring: Ring, county: str) -> dict[str, Any]:
    return {
        "geometry": {"type": "Polygon", "coordinates": [[*ring, ring[0]]]},
        "properties": {
            "id": alert_id,
            "event": "Polygon Warning",
            "affectedZones": [f"{_ZONES_URL}/county/{county}"],
        },
    }


class _Service:
    """Answers ``point=`` and ``zone=`` the way the service does."""

    def __init__(self, zones: ZoneSet, alerts: list[dict[str, Any]]) -> None:
        self.zones = zones
        self.alerts = alerts
        self.lost: set[str] = set()  # alert IDs the zone reply leaves out
        self.point_calls: list[str] = []
        self.zone_calls: list[list[str]] = []

    @staticmethod
    def _codes(alert: dict[str, Any]) -> set[str]:
        return {url.rsplit("/", 1)[1] for url in alert["properties"]["affectedZones"]}

    def get(self, url: str) -> dict[str, Any]:
        query = parse_qs(urlparse(url).query)
        if "point" in query:
            self.point_calls.append(query["point"][0])
            lat, lon = (float(value) for value in query["point"][0].split(","))
            inside = {hit.code for hit in self.zones.containing(lat, lon)}
            found = []
            for alert in self.alerts:
                in_polygon = in_alert_polygon(lat, lon, alert["geometry"])
                if in_polygon or (in_polygon is None and self._codes(alert) & inside):
                    found.append(alert)
            return {"features": found}
        asked = query["zone"][0].split(",")
        self.zone_calls.append(asked)
        return {
            "features": [
                alert
                for alert in self.alerts
                if self._codes(alert) & set(asked)
                and alert["properties"]["id"] not in self.lost
            ]
        }


@pytest.fixture(scope="module")
def parity() -> Any:
    spec = importlib.util.spec_from_file_location(
        "nws_zone_parity", _ROOT / "scripts" / "nws_zone_parity.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["nws_zone_parity"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def zones() -> ZoneSet:
    return _lattice()


# Inside the square NYZ065 / NYC065 (40.5 to 41.0 north, 74.5 to 74.0 west).
_POINT = (40.7033, -74.0170)
# 150 m inside the same square's western edge: NYZ064 counts through the band.
_BAND_POINT = (40.7033, -74.4982)

_ALERTS = [
    _zone_alert("own-zone", "NYZ065"),
    _zone_alert("own-county", "NYC065"),
    _zone_alert("next-door", "NYZ064"),
    _zone_alert("far", "NYZ000"),
    _polygon_alert("around", _square(-74.1, 40.65, -73.95, 40.75), "NYC065"),
    _polygon_alert("beside", _square(-74.20, 40.65, -74.08, 40.75), "NYC065"),
]


def _run(
    parity, monkeypatch, capsys, service: _Service, points, radius_km=None
) -> tuple[int, str]:
    monkeypatch.setattr(parity, "get", service.get)
    monkeypatch.setattr(parity.time, "sleep", lambda _seconds: None)
    failing = parity.check(service.zones, list(points), radius_km=radius_km)
    return failing, capsys.readouterr().out


def test_where_the_two_agree_the_check_reports_a_match(
    parity, monkeypatch, capsys, zones
):
    service = _Service(zones, _ALERTS)
    failing, out = _run(parity, monkeypatch, capsys, service, [_POINT], 16.0)
    assert failing == 0
    # How many alerts the zone reply holds depends on where the centre fell.
    assert "point= 3   zone= " in out
    assert "here -> 3 (strict 3)" in out
    # Nearby: the polygon 5 km to the west. The zone next door is 40 km off.
    assert "nearby within 16 km -> 1   MATCH\n" in out
    assert "1 of 1 points match" in out

    # With no radius set, as an entry has by default, nothing is nearby and
    # what is here is the same.
    failing, out = _run(parity, monkeypatch, capsys, service, [_POINT])
    assert failing == 0
    assert "here -> 3 (strict 3)   nearby within 0 km -> 0   MATCH\n" in out


def test_the_request_is_made_away_from_the_point_and_names_every_zone_in_range(
    parity, monkeypatch, capsys, zones
):
    """The zone list is not the list for the point: it is calculated around a
    centre 24 to 56 km away and holds every zone the point needs."""
    service = _Service(zones, _ALERTS)
    _failing, out = _run(parity, monkeypatch, capsys, service, [_POINT])
    assert service.point_calls == [f"{_POINT[0]},{_POINT[1]}"]
    (asked,) = service.zone_calls
    assert asked == sorted(set(asked))
    needed = {hit.code for hit in zones.resolve(*_POINT, radius_km=16.0, max_zones=999)}
    assert needed <= set(asked)
    assert asked != request_codes(zones, *_POINT, 16.0)
    away = float(out.split("from a centre ")[1].split(" km away")[0])
    assert 24.0 <= away <= 57.0
    assert f"asked about {len(asked)} zones in 1 request(s)" in out


def test_an_alert_only_the_band_admits_is_a_match_with_extras(
    parity, monkeypatch, capsys, zones
):
    service = _Service(zones, _ALERTS)
    failing, out = _run(parity, monkeypatch, capsys, service, [_BAND_POINT])
    assert failing == 0
    assert "MATCH+\n" in out
    assert "extra, from the band   : Zone Product  (next-door)" in out
    assert "(strict 2)" in out


def test_an_alert_point_returns_and_the_zone_reply_loses_is_reported_and_fails(
    parity, monkeypatch, capsys, zones
):
    """The condition the script exists to find. Without this the comparison
    could be broken and every run would still print MATCH."""
    service = _Service(zones, _ALERTS)
    service.lost = {"own-zone"}
    failing, out = _run(parity, monkeypatch, capsys, service, [_POINT, _BAND_POINT])
    assert failing == 2
    assert out.count("DIFFER\n") == 2
    assert "own-zone" in out
    assert "0 of 2 points match" in out


def test_an_alert_placed_here_that_point_does_not_return_fails(
    parity, monkeypatch, capsys, zones
):
    """The other direction: something extra that the band does not explain."""
    service = _Service(zones, _ALERTS)
    real_get = service.get

    def without_the_polygon_alert(url: str) -> dict[str, Any]:
        reply = real_get(url)
        if "point=" in url:
            reply["features"] = [
                alert
                for alert in reply["features"]
                if alert["properties"]["id"] != "around"
            ]
        return reply

    monkeypatch.setattr(parity, "get", without_the_polygon_alert)
    monkeypatch.setattr(parity.time, "sleep", lambda _seconds: None)
    failing = parity.check(zones, [_POINT])
    out = capsys.readouterr().out
    assert failing == 1
    assert "DIFFER\n" in out
    assert "around" in out


def _point_reply_without(service: Any, *left_out: str) -> Any:
    """The service, with ``point=`` not returning the alerts named: what it
    answers where its own shape of a zone does not reach the point."""
    real_get = service.get

    def get(url: str) -> dict[str, Any]:
        reply = real_get(url)
        if "point=" in url:
            reply["features"] = [
                alert
                for alert in reply["features"]
                if alert["properties"]["id"] not in left_out
            ]
        return reply

    return get


def test_an_extra_alert_for_a_zone_whose_edge_is_within_tolerance_is_a_match(
    parity, monkeypatch, capsys, zones
):
    """Found on the coast of Santa Catalina Island on 25 November 2026: a
    point 70 to 90 m inside the simplified outline of the island's zone,
    where the service returned none of the island's advisories. The shapes
    are simplified by up to the tolerance, so that near an edge the dataset
    cannot say which side the point is on. Showing the alert there is the
    tolerance's cost, as the band is, and not a difference."""
    service = _Service(zones, _ALERTS)
    monkeypatch.setattr(
        parity, "get", _point_reply_without(service, "own-zone", "own-county")
    )
    monkeypatch.setattr(parity.time, "sleep", lambda _seconds: None)

    failing = parity.check(zones, [_BAND_POINT])  # 150 m inside the edge

    out = capsys.readouterr().out
    assert failing == 0
    assert "MATCH+\n" in out
    assert "at the edge of: ['county:NYC065', 'forecast:NYZ065']" in out
    assert "extra, at a zone's edge: Zone Product  (own-zone)" in out
    assert "extra, at a zone's edge: Zone Product  (own-county)" in out
    assert "extra, from the band   : Zone Product  (next-door)" in out
    assert "well inside" not in out


def test_an_extra_alert_for_a_zone_the_point_is_well_inside_still_fails(
    parity, monkeypatch, capsys, zones
):
    """1.4 km from the nearest edge, the tolerance explains nothing."""
    service = _Service(zones, _ALERTS)
    monkeypatch.setattr(parity, "get", _point_reply_without(service, "own-zone"))
    monkeypatch.setattr(parity.time, "sleep", lambda _seconds: None)

    failing = parity.check(zones, [_POINT])

    out = capsys.readouterr().out
    assert failing == 1
    assert "DIFFER\n" in out
    assert "extra, well inside     : Zone Product  (own-zone)" in out
    assert "at the edge of" not in out


def test_an_extra_alert_whose_polygon_holds_the_point_fails_even_at_a_zone_s_edge(
    parity, monkeypatch, capsys, zones
):
    """A polygon comes from the service as drawn. Nothing was simplified, so
    being near the edge of a zone does not excuse it."""
    at_the_edge = _polygon_alert(
        "drawn", _square(-74.4990, 40.65, -74.40, 40.75), "NYC065"
    )
    service = _Service(zones, [*_ALERTS, at_the_edge])
    monkeypatch.setattr(parity, "get", _point_reply_without(service, "drawn"))
    monkeypatch.setattr(parity.time, "sleep", lambda _seconds: None)

    failing = parity.check(zones, [_BAND_POINT])

    out = capsys.readouterr().out
    assert failing == 1
    assert "extra, well inside     : Polygon Warning  (drawn)" in out


def test_a_point_that_differs_is_written_to_disk_with_both_replies(
    parity, monkeypatch, capsys, zones, tmp_path
):
    """The one that got away on 25 November 2026 was only printed, and the
    lines scrolled out of reach. What NWS has in effect cannot be asked for
    again, so the point, the zones and both replies are kept the moment the
    difference is found."""
    service = _Service(zones, _ALERTS)
    monkeypatch.setattr(parity, "get", _point_reply_without(service, "own-zone"))
    monkeypatch.setattr(parity.time, "sleep", lambda _seconds: None)
    save = tmp_path / "kept.jsonl"

    failing = parity.check(zones, [_POINT, _BAND_POINT, _POINT], save)

    assert failing == 2  # the point well inside, twice; at the edge it is a match
    lines = save.read_text().splitlines()
    assert len(lines) == 2
    record = json.loads(lines[0])
    assert record["point"] == list(_POINT)
    assert record["extra_well_inside"] == ["own-zone"]
    assert record["missing_locally"] == []
    assert "forecast:NYZ065" in record["containing"]
    assert {a["properties"]["id"] for a in record["zone_reply"]} >= {"own-zone"}
    assert "own-zone" not in {a["properties"]["id"] for a in record["point_reply"]}
    assert record["point_reply"] and record["zones_asked"] == sorted(
        record["zones_asked"]
    )
    assert len(record["centre"]) == 2 and record["requests"] >= 1
    assert dt.datetime.fromisoformat(record["checked_at"]).tzinfo is not None
    assert capsys.readouterr().out.count(f"saved, with both replies: {save}") == 2


def test_points_that_match_write_nothing(parity, monkeypatch, zones, tmp_path):
    service = _Service(zones, _ALERTS)
    monkeypatch.setattr(parity, "get", service.get)
    monkeypatch.setattr(parity.time, "sleep", lambda _seconds: None)
    save = tmp_path / "kept.jsonl"

    assert parity.check(zones, [_POINT, _BAND_POINT], save) == 0

    assert not save.exists()


def test_a_file_that_cannot_be_written_does_not_stop_the_check(
    parity, monkeypatch, capsys, zones, tmp_path
):
    service = _Service(zones, _ALERTS)
    monkeypatch.setattr(parity, "get", _point_reply_without(service, "own-zone"))
    monkeypatch.setattr(parity.time, "sleep", lambda _seconds: None)

    failing = parity.check(zones, [_POINT, _POINT], tmp_path)  # a directory

    assert failing == 2
    assert capsys.readouterr().out.count("could not be saved") == 2


def test_the_file_a_run_keeps_is_one_git_already_ignores(parity):
    """The repository ignores ``*-probe-*.jsonl``: sampled output from the
    scripts, which holds raw replies and the points asked about."""
    name = parity.probe_file(
        dt.datetime(2026, 11, 25, 18, 19, 41, tzinfo=dt.timezone.utc)
    )
    assert str(name) == "nws-zone-parity-probe-20261125T181941Z.jsonl"
    assert fnmatch.fnmatch(name.name, "*-probe-*.jsonl")
    ignored = (Path(__file__).parent.parent / ".gitignore").read_text().splitlines()
    assert "*-probe-*.jsonl" in ignored


def test_the_command_line_keeps_differences_unless_told_where(
    parity, monkeypatch, zones, tmp_path
):
    """``check`` and ``run`` always keep them: in a file named for the time
    in the directory the script is run from, or where ``--save`` says."""
    service = _Service(zones, _ALERTS)
    monkeypatch.setattr(parity, "get", _point_reply_without(service, "own-zone"))
    monkeypatch.setattr(parity.time, "sleep", lambda _seconds: None)
    monkeypatch.setattr(parity, "load_dataset", lambda _path: zones)
    monkeypatch.chdir(tmp_path)
    point = f"{_POINT[0]},{_POINT[1]}"

    monkeypatch.setattr(sys, "argv", ["nws_zone_parity.py", "check", "data", point])
    assert parity.main() == 1
    (kept,) = tmp_path.glob("nws-zone-parity-probe-*.jsonl")
    assert json.loads(kept.read_text())["point"] == list(_POINT)

    chosen = tmp_path / "elsewhere.jsonl"
    monkeypatch.setattr(
        sys,
        "argv",
        ["nws_zone_parity.py", "check", "data", point, "--save", str(chosen)],
    )
    assert parity.main() == 1
    assert len(chosen.read_text().splitlines()) == 1


def test_a_long_list_is_sent_in_parts_and_an_alert_in_two_parts_counts_once(
    parity, monkeypatch, capsys, zones
):
    """At 400 km every one of the 336 codes is asked about, in more than one
    request. The alert naming the first code and the last comes back in two
    replies and must be counted once."""
    monkeypatch.setattr(parity, "RADIUS_KM", 400.0)
    spanning = _zone_alert("spanning", "NYC000", "NYZ167")
    service = _Service(zones, [*_ALERTS, spanning])
    failing, out = _run(parity, monkeypatch, capsys, service, [_POINT])
    assert failing == 0
    assert len(service.zone_calls) >= 2
    assert all(len(part) <= 300 for part in service.zone_calls)
    asked = [code for part in service.zone_calls for code in part]
    assert len(asked) == len(set(asked)) == 336
    assert sum("NYC000" in part for part in service.zone_calls) == 1
    assert sum("NYZ167" in part for part in service.zone_calls) == 1
    assert not any({"NYC000", "NYZ167"} <= set(part) for part in service.zone_calls)
    assert f"in {len(service.zone_calls)} request(s)" in out
    assert "zone= 7 " in out  # seven different alerts, the spanning one once


def test_the_request_covers_every_position_the_hold_keeps_it_for(
    parity, monkeypatch, capsys, zones
):
    """Every entry holds its record for at least 50 km, so the request is the
    one it makes anywhere within that of the point: from the same centre, it
    holds every zone that far around. At radius 0 that is wider than the
    radius and the offset alone would ask about."""
    from custom_components.cap_alerts.providers.nws_offset import MIN_HOLD_KM

    assert MIN_HOLD_KM == 50.0
    service = _Service(zones, _ALERTS)
    _failing, _out = _run(parity, monkeypatch, capsys, service, [_POINT])
    (asked,) = service.zone_calls
    held = zones.resolve(*_POINT, radius_km=MIN_HOLD_KM, max_zones=999)
    assert {hit.code for hit in held} <= set(asked)


def test_the_radius_is_taken_from_the_command_line_and_checked(
    parity, monkeypatch, zones, tmp_path
):
    seen: list[Any] = []
    monkeypatch.setattr(parity, "load_dataset", lambda _path: zones)
    monkeypatch.setattr(
        parity, "check", lambda _zones, _points, _save, radius: seen.append(radius)
    )
    monkeypatch.chdir(tmp_path)
    point = f"{_POINT[0]},{_POINT[1]}"
    for given, taken in ((None, 0.0), ("16", 16.0), ("0", 0.0), ("400", 400.0)):
        argv = ["nws_zone_parity.py", "check", "data", point]
        if given is not None:
            argv += ["--radius", given]
        monkeypatch.setattr(sys, "argv", argv)
        parity.main()
        assert seen.pop() == taken
    for bad in ("-1", "401", "nan", "inf", "16km", ""):
        monkeypatch.setattr(
            sys, "argv", ["nws_zone_parity.py", "check", "data", point, "--radius", bad]
        )
        with pytest.raises(SystemExit):
            parity.main()
    assert seen == []


def test_a_reply_past_the_limit_is_refused_and_one_within_it_is_read(
    parity, monkeypatch
):
    class Reply:
        def __init__(self, body: bytes) -> None:
            self.body = body

        def read(self, limit: int = -1) -> bytes:
            return self.body if limit < 0 else self.body[:limit]

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr(parity, "MAX_REPLY_BYTES", 100)
    small = json.dumps({"type": "FeatureCollection", "features": []}).encode()
    monkeypatch.setattr(
        parity.urllib.request, "urlopen", lambda _request, timeout: Reply(small)
    )
    assert parity.get(f"{parity.API}/alerts/active?area=NY")["features"] == []

    monkeypatch.setattr(
        parity.urllib.request, "urlopen", lambda _request, timeout: Reply(b" " * 101)
    )
    with pytest.raises(ValueError, match="larger than 100 bytes"):
        parity.get(f"{parity.API}/alerts/active?point=40.7033,-74.017")
