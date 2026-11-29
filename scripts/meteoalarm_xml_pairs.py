#!/usr/bin/env python3
"""Capture MeteoAlarm warnings both ways: the feed's JSON entry and its CAP XML.

Read-only. One GET per country feed, then up to ``--per-feed`` per-warning XML
documents from ``feeds-{slug}/{uuid}``, chosen newest first so that each adds
something the earlier picks lack: a sender, references, geocodes, polygons,
several areas, more than two languages. Each pair is written as
``<CC>_<uuid>.json`` and ``<CC>_<uuid>.xml``.

It is the measurement behind ``providers/meteoalarm_xml.py`` (#56). Its first
run, on 2026-11-29, took 63 pairs from the 35 feeds that had warnings and
downloaded 29 MB. Re-run it before changing the transcoder's rules, then:

    CAP_ALERTS_METEOALARM_PAIRS=<dir> pytest tests/test_meteoalarm_xml.py

Usage (run with the project's virtualenv):
    scripts/meteoalarm_xml_pairs.py <dir> [--per-feed 4] [--country NO ...]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.cap_alerts.const import METEOALARM_COUNTRY_SLUGS
from custom_components.cap_alerts.providers.meteoalarm import METEOALARM_FEED_URL

USER_AGENT = "cap_alerts-meteoalarm-xml-pairs/1.0"
FEED_TIMEOUT = 90
DOCUMENT_TIMEOUT = 40
PAUSE_S = 0.3


def fetch(url: str, timeout: int) -> tuple[int | str, bytes]:
    """``(status, body)``; the status is the error's name when there is none."""
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as err:
        return err.code, b""
    except OSError as err:  # URLError and TimeoutError are both OSError
        return type(err).__name__, b""


def traits(warning: dict[str, Any]) -> set[str]:
    """What a warning would add to the sample."""
    alert = warning.get("alert") or {}
    blocks = alert.get("info") or []
    areas = [area for block in blocks for area in (block.get("area") or [])]
    found = {"sender:" + str(alert.get("sender", ""))}
    if alert.get("references"):
        found.add("references")
    if any(area.get("geocode") for area in areas):
        found.add("geocode")
    if any(area.get("polygon") for area in areas):
        found.add("polygon")
    if any(len(block.get("area") or []) > 1 for block in blocks):
        found.add("several areas")
    if len(blocks) > 2:
        found.add("three languages")
    return found


def pick(warnings: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Newest first, each one adding a trait the earlier picks lack."""
    ordered = sorted(
        warnings,
        key=lambda w: str((w.get("alert") or {}).get("sent", "")),
        reverse=True,
    )
    covered: set[str] = set()
    picked: list[dict[str, Any]] = []
    for warning in ordered:
        found = traits(warning)
        if picked and found <= covered:
            continue
        picked.append(warning)
        covered |= found
        if len(picked) >= limit:
            break
    return picked


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("directory", type=Path)
    parser.add_argument("--per-feed", type=int, default=4)
    parser.add_argument("--country", nargs="*", default=[])
    args = parser.parse_args()
    args.directory.mkdir(parents=True, exist_ok=True)

    wanted = {code.upper() for code in args.country}
    pairs = total = 0
    for code, slug in sorted(METEOALARM_COUNTRY_SLUGS.items()):
        if wanted and code not in wanted:
            continue
        feed_url = METEOALARM_FEED_URL.format(country=slug)
        status, body = fetch(feed_url, FEED_TIMEOUT)
        total += len(body)
        if status != 200:
            print(f"{code} {slug}: feed {status}")
            continue
        try:
            listed = json.loads(body).get("warnings") or []
        except (ValueError, AttributeError):
            print(f"{code} {slug}: feed is not the warnings JSON")
            continue
        warnings = [w for w in listed if isinstance(w, dict) and w.get("uuid")]
        saved = 0
        for warning in pick(warnings, args.per_feed):
            status, xml = fetch(f"{feed_url}/{warning['uuid']}", DOCUMENT_TIMEOUT)
            total += len(xml)
            if status == 200 and xml:
                stem = args.directory / f"{code}_{warning['uuid']}"
                stem.with_suffix(".json").write_text(
                    json.dumps(warning, ensure_ascii=False), encoding="utf-8"
                )
                stem.with_suffix(".xml").write_bytes(xml)
                saved += 1
            else:
                print(f"{code} {slug}: document {warning['uuid']} {status}")
            time.sleep(PAUSE_S)
        pairs += saved
        print(f"{code} {slug}: {len(warnings)} warnings, {saved} pairs")
    print(f"{pairs} pairs, {total / 1e6:.1f} MB downloaded")
    return 0


if __name__ == "__main__":
    sys.exit(main())
