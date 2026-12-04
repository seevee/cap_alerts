#!/usr/bin/env python3
"""What the NWS local mode costs: time on this machine, and bytes per poll (#316).

Two commands, for the two figures the documentation needs.

    nws_local_cost.py time DATASET
    nws_local_cost.py size DATASET [LAT,LON ...]

``time`` uses no network. It loads the dataset, then at nine public places
and five radii, from 0 (an entry's when none is set) to 400 km, it does what
one poll does apart from the request itself:
draws an offset, lists the zones to ask about, and places a reply. The reply
is made up, with one zone-only alert for every zone asked about, which is
many times what the service has in effect on any day. That does not make the
placing figure a ceiling. Most of the time goes on finding the zones within
the radius of the place, which is done whatever the reply holds: an empty
reply takes nearly as long as a full one, and the figure follows the radius
and how detailed the zones are there.

It prints the machine, the time and memory the dataset took to load, and per
radius three figures for each step: the median and the worst of the polls made
one after another, and the worst of one poll at each place made after a short
pause, since a real poll does not follow straight after another. Quote the
median as the usual cost and the largest of the three as the worst seen. The
worst figures vary from run to run on a machine doing other work: on a desktop
the worst placing time at 400 km was 153 ms in one run and 531 ms in the next.
Run it on the hardware in question, more than once. On Home Assistant OS that
is inside the core container, where the integration's imports resolve:

    docker exec homeassistant python3 /config/nws_local_cost.py \\
        --integration /config time /config/.storage/cap_alerts.nws_zones.jsonl.gz

``size`` asks the live service. For each place and radius it sends the
requests one poll would send and prints how many there were, how many alerts
came back, the bytes of the reply bodies as received (gzip) and after
decompression, the largest single reply, and how long this machine took to
decode and place them, measured once, after the wait for the network. It first
prints the national count of active alerts, because the figures mean nothing
without knowing how busy the day was. Run it when ``nws_zone_parity.py scan``
shows a busy day.

The requests name zones only, calculated from an offset centre as the mode
calculates them. The places default to nine city centres and open country.
Points given on the command line are used the same way: use public places,
never a home.

Needs the integration importable. ``--integration DIR`` names the directory
that holds ``custom_components``; the default is the checkout this script is
in. ``size`` needs network access to api.weather.gov.
"""

from __future__ import annotations

import argparse
import gzip
import json
import platform
import random
import statistics
import sys
import time
import urllib.request
import zlib
from pathlib import Path
from typing import Any

API = "https://api.weather.gov"
# The most of one reply that is read, as received and after decompression.
# Far above any real reply (the largest measured is under a megabyte), so
# that a reply that would not end, or would unpack without end, is a failed
# request and not the machine's memory.
MAX_REPLY_BYTES = 64 * 1024 * 1024
RADII_KM = (0.0, 16.0, 100.0, 161.0, 400.0)
HYSTERESIS_PCT = 50.0
PAUSE_SECONDS = 0.5
PLACES: tuple[tuple[str, float, float], ...] = (
    ("New York", 40.7128, -74.0060),
    ("Raleigh", 35.78, -78.64),
    ("Chicago", 41.88, -87.63),
    ("Denver", 39.74, -104.99),
    ("Nevada", 39.5, -116.8),
    ("Anchorage", 61.22, -149.9),
    ("Miami", 25.76, -80.19),
    ("Honolulu", 21.3, -157.85),
    ("Aleutians", 52.0, 179.5),
)
_URL_TYPE = {"forecast": "forecast", "marine": "forecast", "county": "county"}

Place = tuple[str, float, float]


def _integration(root: str | None) -> Any:
    """The integration's placing code, imported from ``root`` or this checkout."""
    base = Path(root) if root else Path(__file__).resolve().parent.parent
    sys.path.insert(0, str(base))
    from types import SimpleNamespace

    from custom_components.cap_alerts.const import USER_AGENT
    from custom_components.cap_alerts.providers import nws_matching, nws_zones
    from custom_components.cap_alerts.providers.nws_offset import (
        MIN_HOLD_KM,
        LockStore,
    )

    return SimpleNamespace(
        user_agent=USER_AGENT.format("cost"),
        matching=nws_matching,
        zones=nws_zones,
        LockStore=LockStore,
        min_hold_km=MIN_HOLD_KM,
    )


def load_dataset(code: Any, path: str) -> Any:
    opener = gzip.open if path.endswith(".gz") else open
    with opener(path, "rb") as lines:
        return code.zones.ZoneSet.from_lines(lines)


def request_for(
    code: Any, zones: Any, lat: float, lon: float, radius: float, seed: int | None
) -> tuple[tuple[float, float], float, list[str], float]:
    """The apparent centre, the request radius, the codes, and the seconds it took.

    With a seed the offset is the same on every run, which is what makes runs
    at the public places comparable. Without one it is drawn as the
    integration draws it, from the system's random source.
    """
    rng = random.Random(seed) if seed is not None else random.SystemRandom()
    store = code.LockStore(rng=rng)
    lock = store.lock_for(
        lat,
        lon,
        radius_km=radius,
        hysteresis_pct=HYSTERESIS_PCT,
        today=1,
        min_hold_km=code.min_hold_km,
    )
    reach = lock.request_radius_km(radius)
    started = time.perf_counter()
    codes = code.matching.request_codes(zones, *lock.centre, reach)
    return lock.centre, reach, codes, time.perf_counter() - started


def made_up_reply(
    zones: Any, centre: tuple[float, float], reach: float, codes: list[str]
) -> list[dict[str, Any]]:
    """One zone-only alert for every zone asked about, in each layer it has.

    Some codes name both a fire zone and a forecast zone, so there are more
    alerts than codes.
    """
    asked = set(codes)
    hits = zones.resolve(
        *centre, radius_km=reach + zones.max_tolerance_km + 50.0, max_zones=len(zones)
    )
    return [
        {
            "geometry": None,
            "properties": {
                "id": f"urn:made-up:{hit.layer}:{hit.code}",
                "event": "Made-up Advisory",
                "affectedZones": [
                    f"{API}/zones/{_URL_TYPE.get(hit.layer, hit.layer)}/{hit.code}"
                ],
                "geocode": {"UGC": [hit.code]},
            },
        }
        for hit in hits
        if hit.code in asked
    ]


def _machine() -> str:
    model = ""
    for source in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model"):
        try:
            model = Path(source).read_text(errors="replace").strip("\x00\n ")
            break
        except OSError:
            continue
    # The board's model where the kernel reports one. Never the host name.
    parts = [model or "model not reported", platform.machine()]
    return f"{', '.join(parts)}; Python {platform.python_version()}"


def _peak_mb() -> float | None:
    try:
        import resource
    except ImportError:  # not on Windows
        return None
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / (1024 * 1024 if sys.platform == "darwin" else 1024)


def _ms(seconds: list[float]) -> str:
    return f"{statistics.median(seconds) * 1000:8.1f} {max(seconds) * 1000:8.1f}"


def time_it(code: Any, dataset: str, rounds: int) -> int:
    """Print the time each step of a poll takes here. Returns 0."""
    print(f"machine: {_machine()}")
    before = _peak_mb()
    started = time.perf_counter()
    zones = load_dataset(code, dataset)
    loaded = time.perf_counter() - started
    after = _peak_mb()
    print(
        f"dataset: {len(zones)} zones, loaded in {loaded:.2f} s, "
        f"{zones.resident_bytes() / 1_048_576:.1f} MB resident"
    )
    if before is not None and after is not None:
        print(
            f"peak memory of this process: {before:.0f} MB with the integration "
            f"imported, {after:.0f} MB after loading"
        )
    print(
        f"{len(PLACES)} places, {rounds} polls at each; reply made up, "
        "one alert for every zone asked about"
    )
    print(
        "radius km  requests     zones    alerts   "
        "list the zones, ms             place the reply, ms"
    )
    print(
        "           per poll    (most)    (most)     "
        "median    worst  after pause     median    worst  after pause"
    )
    for radius in RADII_KM:
        listing: list[float] = []
        placing: list[float] = []
        rested_listing = rested_placing = 0.0
        requests: list[int] = []
        most_zones = most_alerts = 0
        for index, (_name, lat, lon) in enumerate(PLACES):
            for attempt in range(rounds):
                centre, reach, codes, took = request_for(
                    code, zones, lat, lon, radius, 100 * index + attempt
                )
                listing.append(took)
                requests.append(len(code.matching.split_codes(codes)))
                most_zones = max(most_zones, len(codes))
                reply = made_up_reply(zones, centre, reach, codes)
                most_alerts = max(most_alerts, len(reply))
                started = time.perf_counter()
                code.matching.place_alerts(zones, reply, lat, lon, radius)
                placing.append(time.perf_counter() - started)
            # One more poll at this place, as a real one comes: after a pause.
            time.sleep(PAUSE_SECONDS)
            centre, reach, codes, took = request_for(
                code, zones, lat, lon, radius, 100 * index + rounds
            )
            rested_listing = max(rested_listing, took)
            reply = made_up_reply(zones, centre, reach, codes)
            time.sleep(PAUSE_SECONDS)
            started = time.perf_counter()
            code.matching.place_alerts(zones, reply, lat, lon, radius)
            rested_placing = max(rested_placing, time.perf_counter() - started)
        low, high = min(requests), max(requests)
        span = str(low) if low == high else f"{low}-{high}"
        print(
            f"{radius:9g}  {span:>8}  {most_zones:8d}  {most_alerts:8d}   "
            f"{_ms(listing)}  {rested_listing * 1000:11.1f}   "
            f"{_ms(placing)}  {rested_placing * 1000:11.1f}"
        )
    return 0


def fetch(url: str, user_agent: str) -> tuple[int, bytes]:
    """One reply: the bytes as received, and the body after decompression."""
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": user_agent,
            "Accept": "application/geo+json",
            "Accept-Encoding": "gzip",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        raw = response.read(MAX_REPLY_BYTES + 1)
        packed = response.headers.get("Content-Encoding", "").lower() == "gzip"
    if len(raw) > MAX_REPLY_BYTES:
        raise ValueError(f"reply larger than {MAX_REPLY_BYTES} bytes")
    return len(raw), _unpacked(raw) if packed else raw


def _unpacked(raw: bytes) -> bytes:
    """A gzip body decompressed, or ``ValueError`` past ``MAX_REPLY_BYTES``."""
    inflater = zlib.decompressobj(16 + zlib.MAX_WBITS)
    try:
        body = inflater.decompress(raw, MAX_REPLY_BYTES + 1)
    except zlib.error as err:
        raise ValueError(f"reply is not gzip: {err}") from None
    if len(body) > MAX_REPLY_BYTES or inflater.unconsumed_tail:
        raise ValueError(f"reply larger than {MAX_REPLY_BYTES} bytes decompressed")
    return body


def size_it(
    code: Any, dataset: str, places: list[Place], *, typed: bool = False
) -> int:
    """Print what one poll receives at each place and radius. Returns 0, or 1 if a request failed.

    ``typed`` says the places were typed on the command line. Such a place may
    not be public, and with a fixed seed its offset could be worked out from
    this script, and the place from the zones asked about. Its offset is
    drawn afresh instead, as the integration's is.
    """
    zones = load_dataset(code, dataset)
    print(f"machine: {_machine()}")
    stamp = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    failed = 0
    try:
        _, body = fetch(f"{API}/alerts/active/count", code.user_agent)
        print(f"{stamp}: {json.loads(body).get('total')} alerts active nationally")
    except (OSError, ValueError) as err:
        print(f"{stamp}: national count not read ({type(err).__name__})")
    print(
        "place       radius km  requests  alerts   bytes received  "
        "decompressed  largest reply   decode ms  place ms"
    )
    for index, (name, lat, lon) in enumerate(places):
        for radius in RADII_KM:
            _centre, _reach, codes, _took = request_for(
                code, zones, lat, lon, radius, None if typed else index
            )
            parts = code.matching.split_codes(codes)
            wire = whole = largest = 0
            decode = 0.0
            found: dict[Any, Any] = {}
            try:
                for part in parts:
                    time.sleep(PAUSE_SECONDS)
                    received, body = fetch(
                        f"{API}/alerts/active?zone={','.join(part)}", code.user_agent
                    )
                    wire += received
                    whole += len(body)
                    largest = max(largest, len(body))
                    started = time.perf_counter()
                    features = json.loads(body)["features"]
                    decode += time.perf_counter() - started
                    for feature in features:
                        found.setdefault(feature["properties"]["id"], feature)
            except (OSError, ValueError, KeyError, TypeError) as err:
                failed += 1
                print(f"{name[:10]:10}  {radius:9g}  failed: {type(err).__name__}")
                continue
            started = time.perf_counter()
            code.matching.place_alerts(zones, list(found.values()), lat, lon, radius)
            placed = time.perf_counter() - started
            print(
                f"{name[:10]:10}  {radius:9g}  {len(parts):8d}  {len(found):6d}  "
                f"{wire:15,d}  {whole:12,d}  {largest:13,d}  "
                f"{decode * 1000:10.1f}  {placed * 1000:8.1f}"
            )
    return 1 if failed else 0


def _point(text: str) -> Place:
    try:
        lat, lon = (float(part) for part in text.split(","))
    except ValueError:
        raise argparse.ArgumentTypeError(f"not LAT,LON: {text!r}") from None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise argparse.ArgumentTypeError(f"not a position on the Earth: {text!r}")
    return (text, lat, lon)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--integration",
        metavar="DIR",
        help="the directory holding custom_components (default: this checkout)",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    sub = commands.add_parser("time", help="time each step of a poll, no network")
    sub.add_argument("dataset")
    sub.add_argument("--rounds", type=int, default=5, help="polls per place (5)")
    sub = commands.add_parser("size", help="measure the live replies of a poll")
    sub.add_argument("dataset")
    sub.add_argument("points", nargs="*", type=_point, metavar="LAT,LON")
    args = parser.parse_args()
    code = _integration(args.integration)
    if args.command == "time":
        return time_it(code, args.dataset, max(1, args.rounds))
    # A point typed here is shown by its number, so that the table can be
    # passed on without the position in it.
    typed = [(f"point {n}", lat, lon) for n, (_, lat, lon) in enumerate(args.points, 1)]
    return size_it(code, args.dataset, typed or list(PLACES), typed=bool(typed))


if __name__ == "__main__":
    sys.exit(main())
