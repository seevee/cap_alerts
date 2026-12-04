"""scripts/nws_local_cost.py: the time and the bytes one local-mode poll costs.

The script is run by hand, on the hardware in question and against the live
service. These tests hold it to what its figures are said to be: the requests
are the ones the mode would send and name zones only, the bytes are counted
before and after decompression, an alert that comes back in two replies is
counted once, and one failed request does not lose the rest of the table.
"""

from __future__ import annotations

import gzip
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any, Self
from urllib.parse import parse_qs, urlparse

import pytest

from custom_components.cap_alerts.providers.nws_matching import REQUEST_LIMIT

from .test_nws_zone_parity import _ALERTS, _POINT, _lattice, _Service

_ROOT = Path(__file__).parent.parent
_HERE = [("Battery Park", *_POINT)]


@pytest.fixture(scope="module")
def cost() -> Any:
    spec = importlib.util.spec_from_file_location(
        "nws_local_cost", _ROOT / "scripts" / "nws_local_cost.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["nws_local_cost"] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def code(cost, monkeypatch) -> Any:
    monkeypatch.setattr(cost, "load_dataset", lambda _code, _path: _lattice())
    monkeypatch.setattr(cost.time, "sleep", lambda _seconds: None)
    return cost._integration(None)


class _Wire:
    """Stands where ``fetch`` does: answers as the service would, gzipped."""

    def __init__(self, service: _Service, fail_on: int | None = None) -> None:
        self.service = service
        self.urls: list[str] = []
        self.fail_on = fail_on

    def __call__(self, url: str, user_agent: str) -> tuple[int, bytes]:
        assert "cap_alerts" in user_agent.lower()
        self.urls.append(url)
        if "count" in url:
            return 20, b'{"total": 412}'
        if self.fail_on is not None and len(self.urls) - 1 == self.fail_on:
            raise TimeoutError("timed out")
        body = json.dumps(self.service.get(url)).encode()
        return len(gzip.compress(body)), body


class _Reply:
    def __init__(self, raw: bytes, encoding: str | None) -> None:
        self._raw = raw
        self.headers = {"Content-Encoding": encoding} if encoding else {}

    def read(self, limit: int = -1) -> bytes:
        return self._raw if limit < 0 else self._raw[:limit]

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None


@pytest.mark.parametrize("encoding", ["gzip", "GZIP", None])
def test_a_reply_is_measured_as_received_and_read_after_decompression(
    cost, monkeypatch, encoding
):
    body = json.dumps({"features": [{"properties": {"id": n}} for n in range(200)]})
    raw = gzip.compress(body.encode()) if encoding else body.encode()
    sent = []

    def urlopen(request: Any, timeout: float) -> _Reply:
        sent.append((request, timeout))
        return _Reply(raw, encoding)

    monkeypatch.setattr(cost.urllib.request, "urlopen", urlopen)

    received, read = cost.fetch(
        "https://api.weather.gov/alerts/active?zone=NYZ072", "ua"
    )

    assert (received, read) == (len(raw), body.encode())
    assert (received < len(read)) is bool(encoding)
    request, timeout = sent[0]
    assert request.get_header("Accept-encoding") == "gzip"
    assert request.get_header("User-agent") == "ua"
    assert request.get_method() == "GET" and timeout <= 60


def _rows(text: str) -> list[list[str]]:
    return [line.split() for line in text.splitlines() if line.startswith("Battery")]


def test_the_requests_name_zones_only_and_in_lists_the_service_accepts(
    cost, code, monkeypatch, capsys
):
    wire = _Wire(_Service(_lattice(), _ALERTS))
    monkeypatch.setattr(cost, "fetch", wire)

    assert cost.size_it(code, "unused", _HERE) == 0

    asked = [url for url in wire.urls if "count" not in url]
    assert asked
    for url in asked:
        query = parse_qs(urlparse(url).query)
        assert set(query) == {"zone"}
        assert len(query["zone"][0].split(",")) <= REQUEST_LIMIT
        assert str(_POINT[0])[:5] not in url and str(_POINT[1])[:6] not in url
    out = capsys.readouterr().out
    assert "412 alerts active nationally" in out
    assert [row[2] for row in _rows(out)] == ["0", "16", "100", "160", "400"]


def test_the_bytes_are_those_received_and_those_after_decompression(
    cost, code, monkeypatch, capsys
):
    service = _Service(_lattice(), _ALERTS)
    wire = _Wire(service)
    monkeypatch.setattr(cost, "fetch", wire)

    cost.size_it(code, "unused", _HERE)

    first = _rows(capsys.readouterr().out)[0]  # 16 km: one request
    _place, _park, _radius, requests, alerts, received, whole, largest, *_ = first
    body = json.dumps(service.get(wire.urls[1])).encode()
    assert requests == "1"
    assert int(whole.replace(",", "")) == int(largest.replace(",", "")) == len(body)
    assert int(received.replace(",", "")) == len(gzip.compress(body))
    assert int(alerts) == len(json.loads(body)["features"])


def test_an_alert_that_comes_back_in_two_replies_is_counted_once(
    cost, code, monkeypatch, capsys
):
    """At 400 km the lattice needs more than one list, and the alert below
    names a zone in each."""
    lattice = _lattice()
    both = {
        "geometry": None,
        "properties": {
            "id": "wide",
            "event": "Zone Product",
            "affectedZones": [
                f"https://api.weather.gov/zones/{kind}/NY{letter}{n:03d}"
                for kind, letter in (("county", "C"), ("forecast", "Z"))
                for n in range(168)
            ],
        },
    }
    wire = _Wire(_Service(lattice, [both]))
    monkeypatch.setattr(cost, "fetch", wire)

    cost.size_it(code, "unused", _HERE)

    widest = _rows(capsys.readouterr().out)[-1]
    assert int(widest[3]) > 1  # requests
    assert widest[4] == "1"  # alerts


def test_a_request_that_fails_is_reported_and_the_rest_still_measured(
    cost, code, monkeypatch, capsys
):
    wire = _Wire(_Service(_lattice(), _ALERTS), fail_on=1)
    monkeypatch.setattr(cost, "fetch", wire)

    assert cost.size_it(code, "unused", _HERE) == 1

    rows = _rows(capsys.readouterr().out)
    assert rows[0][3:] == ["failed:", "TimeoutError"]
    assert len(rows) == len(cost.RADII_KM) and all(
        "failed:" not in row for row in rows[1:]
    )


def test_timing_needs_no_network_and_prints_a_row_for_each_radius(
    cost, code, monkeypatch, capsys
):
    def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("the timing run must not open a connection")

    monkeypatch.setattr(cost.urllib.request, "urlopen", refuse)
    monkeypatch.setattr(cost, "fetch", refuse)

    pauses: list[float] = []
    monkeypatch.setattr(cost.time, "sleep", pauses.append)

    assert cost.time_it(code, "unused", rounds=1) == 0

    # A real poll comes after minutes of idling, so each place is also timed
    # once after a pause, before listing the zones and before placing.
    assert len(pauses) == 2 * len(cost.PLACES) * len(cost.RADII_KM)
    assert set(pauses) == {cost.PAUSE_SECONDS}
    out = capsys.readouterr().out
    assert "336 zones" in out
    rows = [line.split() for line in out.splitlines() if line[:9].strip().isdigit()]
    assert [row[0] for row in rows] == ["0", "16", "100", "160", "400"]
    assert all(len(row) == 10 for row in rows)
    assert all(float(figure) >= 0.0 for row in rows for figure in row[4:])
    zones_asked = [int(row[2]) for row in rows]
    assert zones_asked == sorted(zones_asked) and zones_asked[0] > 0


def test_the_made_up_reply_has_an_alert_for_every_zone_asked_about_and_no_other(
    cost, code
):
    lattice = _lattice()
    centre, reach, codes, _took = cost.request_for(code, lattice, *_POINT, 100.0, 3)
    reply = cost.made_up_reply(lattice, centre, reach, codes)

    named = {a["properties"]["geocode"]["UGC"][0] for a in reply}
    assert named == set(codes)
    placed = code.matching.place_alerts(lattice, reply, *_POINT, 100.0)
    assert sum(where.here for where in placed) == 2  # its forecast zone and county


def test_the_zones_are_listed_from_the_offset_centre_not_from_the_place(cost, code):
    """What the mode sends, and so what is measured. A list worked out from
    the place itself would also put the place's own surroundings in a public
    request for no reason."""
    lattice = _lattice()
    for seed in range(20):
        centre, reach, codes, _took = cost.request_for(
            code, lattice, *_POINT, 16.0, seed
        )
        assert code.zones.haversine_km(*_POINT, *centre) > 24.0
        assert codes == code.matching.request_codes(lattice, *centre, reach)
    from_the_place = code.matching.request_codes(lattice, *_POINT, reach)
    assert any(
        cost.request_for(code, lattice, *_POINT, 16.0, seed)[2] != from_the_place
        for seed in range(20)
    )


def test_the_machine_line_never_carries_the_host_name(cost, monkeypatch):
    monkeypatch.setattr(cost.platform, "node", lambda: "the-host-name")
    assert "the-host-name" not in cost._machine()


def test_a_point_given_by_hand_is_shown_by_number_not_by_position(
    cost, code, monkeypatch, capsys
):
    monkeypatch.setattr(cost, "fetch", _Wire(_Service(_lattice(), _ALERTS)))
    monkeypatch.setattr(cost, "_integration", lambda _root: code)
    monkeypatch.setattr(
        sys, "argv", ["nws_local_cost.py", "size", "unused", "40.7033,-74.0170"]
    )

    assert cost.main() == 0

    out = capsys.readouterr().out
    assert out.count("point 1 ") == len(cost.RADII_KM)
    assert "40.70" not in out and "74.01" not in out


def test_a_point_that_is_not_a_position_is_refused(cost):
    assert cost._point("40.7033,-74.0170")[1:] == (40.7033, -74.0170)
    for bad in ("40.7", "north,west", "91,0", "0,181", "nan,0", "1,2,3"):
        with pytest.raises(Exception, match="not"):
            cost._point(bad)


def test_a_point_given_by_hand_gets_a_fresh_offset_and_the_public_places_a_fixed_one(
    cost, code, monkeypatch
):
    """A typed point may be a private one. With the fixed seed a public place
    gets, its offset could be worked out from this script and the point from
    the zones asked about, so it is drawn from the system's random source."""
    seeds: list[Any] = []
    real = cost.request_for

    def recorded(code_, zones, lat, lon, radius, seed):
        seeds.append(seed)
        return real(code_, zones, lat, lon, radius, seed)

    monkeypatch.setattr(cost, "request_for", recorded)
    monkeypatch.setattr(cost, "fetch", _Wire(_Service(_lattice(), _ALERTS)))
    monkeypatch.setattr(cost, "_integration", lambda _root: code)

    monkeypatch.setattr(
        sys, "argv", ["nws_local_cost.py", "size", "unused", "40.7033,-74.0170"]
    )
    assert cost.main() == 0
    assert seeds == [None] * len(cost.RADII_KM)

    seeds.clear()
    monkeypatch.setattr(sys, "argv", ["nws_local_cost.py", "size", "unused"])
    assert cost.main() == 0
    assert seeds == [index for index in range(len(cost.PLACES)) for _ in cost.RADII_KM]


def test_without_a_seed_the_offset_comes_from_the_system_s_random_source(
    cost, code, monkeypatch
):
    made: list[Any] = []

    class Source:
        def __init__(self) -> None:
            made.append(self)

        def random(self) -> float:
            return 0.5

    monkeypatch.setattr(cost.random, "SystemRandom", Source)
    cost.request_for(code, _lattice(), *_POINT, 16.0, None)
    assert len(made) == 1
    cost.request_for(code, _lattice(), *_POINT, 16.0, 3)
    assert len(made) == 1


@pytest.mark.parametrize("encoding", [None, "gzip"])
def test_a_reply_past_the_limit_is_refused_as_received_or_decompressed(
    cost, monkeypatch, encoding
):
    monkeypatch.setattr(cost, "MAX_REPLY_BYTES", 1000)
    body = b"x" * 1001
    raw = gzip.compress(body) if encoding else body
    assert len(raw) < 1000 or not encoding
    monkeypatch.setattr(
        cost.urllib.request, "urlopen", lambda _request, timeout: _Reply(raw, encoding)
    )
    with pytest.raises(ValueError, match="larger than 1000 bytes"):
        cost.fetch("https://api.weather.gov/alerts/active?zone=NYZ072", "ua")


def test_a_reply_marked_gzip_that_is_not_is_a_failed_request(cost, monkeypatch):
    monkeypatch.setattr(
        cost.urllib.request,
        "urlopen",
        lambda _request, timeout: _Reply(b"not gzip at all", "gzip"),
    )
    with pytest.raises(ValueError, match="not gzip"):
        cost.fetch("https://api.weather.gov/alerts/active?zone=NYZ072", "ua")
