"""MeteoAlarm CAP XML turned into the country feed's shape (#56).

Each fixture pair is one warning captured both ways on 2026-11-29: the
per-warning CAP XML, and the entry the country feed listed for it. The
transcoder has to give back the entry, and the provider's reader has to make
the same ``CAPAlert`` of both.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from custom_components.cap_alerts.providers.meteoalarm import _warning_to_alert
from custom_components.cap_alerts.providers.meteoalarm_xml import (
    CAP_NS,
    LIST_KEYS,
    warning_from_xml,
)

_PAIRS = Path(__file__).resolve().parent / "fixtures" / "meteoalarm_xml_pairs"
_NAMES = sorted(path.stem for path in _PAIRS.glob("*.xml"))

# A directory of pairs from ``scripts/meteoalarm_xml_pairs.py``, for running
# the same two checks over a fresh capture of every feed.
_CAPTURE = os.environ.get("CAP_ALERTS_METEOALARM_PAIRS", "")


def _pair(directory: Path, name: str) -> tuple[bytes, dict[str, Any]]:
    listed = json.loads((directory / f"{name}.json").read_text(encoding="utf-8"))
    return (directory / f"{name}.xml").read_bytes(), listed


def _as_listed(listed: dict[str, Any]) -> dict[str, Any]:
    """The feed's entry without the one key that is not the document's."""
    alert = {k: v for k, v in listed["alert"].items() if k != "incidents"}
    return {"alert": alert, "uuid": listed["uuid"]}


def _languages(listed: dict[str, Any]) -> list[str]:
    blocks = listed["alert"].get("info") or []
    return sorted({"en"} | {(b.get("language") or "")[:2].lower() for b in blocks})


def _assert_parity(xml: bytes, listed: dict[str, Any]) -> None:
    warning = warning_from_xml(xml, listed["uuid"])
    assert warning == _as_listed(listed)
    for language in _languages(listed):
        if not language:
            continue
        from_xml = _warning_to_alert(warning, language)
        from_feed = _warning_to_alert(listed, language)
        assert from_xml == from_feed, language


def test_there_are_fixture_pairs():
    assert len(_NAMES) == 8


@pytest.mark.parametrize("name", _NAMES)
def test_the_xml_reads_as_the_feed_listed_it(name: str):
    _assert_parity(*_pair(_PAIRS, name))


@pytest.mark.skipif(
    not _CAPTURE,
    reason="set CAP_ALERTS_METEOALARM_PAIRS to a directory of captured pairs",
)
def test_a_fresh_capture_reads_as_the_feed_listed_it():
    directory = Path(_CAPTURE)
    names = sorted(path.stem for path in directory.glob("*.xml"))
    assert names, f"no pairs in {directory}"
    for name in names:
        _assert_parity(*_pair(directory, name))


# ---------------------------------------------------------------------------
# The four rules, each on the document it was found in
# ---------------------------------------------------------------------------


def test_an_info_block_outside_the_cap_namespace_is_not_read():
    """Slovenia's hydrology sender: two ``<info>`` in the XML, one in the feed."""
    xml, listed = _pair(_PAIRS, "si_info_outside_the_namespace")
    assert xml.count(b"<info") == 2

    warning = warning_from_xml(xml, listed["uuid"])

    assert [b["language"] for b in warning["alert"]["info"]] == ["en-GB"]
    assert _warning_to_alert(warning, "en").language_alt == ""


def test_an_empty_element_is_no_key():
    xml, listed = _pair(_PAIRS, "ie_empty_elements_and_incidents")
    assert b"<instruction/>" in xml or b"<instruction></instruction>" in xml

    warning = warning_from_xml(xml, listed["uuid"])

    assert all("instruction" not in block for block in warning["alert"]["info"])


def test_a_carriage_return_does_not_reach_the_text():
    """Greece writes ``&#xD;``. The feed lists a line feed alone."""
    xml, listed = _pair(_PAIRS, "gr_carriage_returns")
    assert b"&#xD;" in xml

    warning = warning_from_xml(xml, listed["uuid"])

    descriptions = [block["description"] for block in warning["alert"]["info"]]
    assert all("\r" not in text for text in descriptions)
    assert any("\n" in text for text in descriptions)


def test_incidents_is_dropped_whatever_it_holds():
    xml = (
        f'<alert xmlns="{CAP_NS[1:-1]}"><identifier>a</identifier>'
        "<msgType>Update</msgType><incidents>0000052572</incidents></alert>"
    )

    warning = warning_from_xml(xml, "u")

    assert warning == {"alert": {"identifier": "a", "msgType": "Update"}, "uuid": "u"}


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------


def test_a_single_element_of_a_list_key_is_still_a_list():
    xml, listed = _pair(_PAIRS, "ie_empty_elements_and_incidents")

    block = warning_from_xml(xml, listed["uuid"])["alert"]["info"][0]

    for key in LIST_KEYS & set(block):
        assert isinstance(block[key], list), key
    assert isinstance(block["area"][0]["geocode"], list)


def test_altitude_ceiling_and_size_are_numbers():
    xml, listed = _pair(_PAIRS, "no_altitude_ceiling")
    area = warning_from_xml(xml, listed["uuid"])["alert"]["info"][0]["area"][0]
    assert (area["altitude"], area["ceiling"]) == (0, 900)

    xml, listed = _pair(_PAIRS, "is_resource_geocode_polygon")
    resource = warning_from_xml(xml, listed["uuid"])["alert"]["info"][0]["resource"]
    assert resource[0]["size"] == 17296


def test_a_number_that_is_not_one_stays_text():
    xml = (
        f'<alert xmlns="{CAP_NS[1:-1]}"><identifier>a</identifier><info><area>'
        "<altitude>sea level</altitude><ceiling>1.5</ceiling></area></info></alert>"
    )

    area = warning_from_xml(xml, "u")["alert"]["info"][0]["area"][0]

    assert area == {"altitude": "sea level", "ceiling": 1.5}


def test_a_repeated_element_that_is_not_a_list_keeps_the_first():
    xml = (
        f'<alert xmlns="{CAP_NS[1:-1]}"><identifier>a</identifier>'
        "<sender>first</sender><sender>second</sender></alert>"
    )

    assert warning_from_xml(xml, "u")["alert"]["sender"] == "first"


# ---------------------------------------------------------------------------
# What is not a document
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "",
        "<html>no</html>",
        "not xml at all",
        b"\xff\xfe\x00",
        '<alert xmlns="urn:oasis:names:tc:emergency:cap:1.1"><identifier>a</identifier></alert>',
        "<alert><identifier>a</identifier></alert>",
        f'<alert xmlns="{CAP_NS[1:-1]}"><sender>s</sender></alert>',
        f'<alert xmlns="{CAP_NS[1:-1]}"><identifier/></alert>',
        f'<alert xmlns="{CAP_NS[1:-1]}"><identifier><x/></identifier></alert>',
    ],
)
def test_what_is_not_a_cap_alert_reads_as_none(text: str | bytes):
    assert warning_from_xml(text, "u") is None


def test_a_document_with_an_entity_declaration_is_refused():
    xml = (
        '<?xml version="1.0"?><!DOCTYPE alert [<!ENTITY e "x">]>'
        f'<alert xmlns="{CAP_NS[1:-1]}"><identifier>&e;</identifier></alert>'
    )

    assert warning_from_xml(xml, "u") is None


def test_a_document_nested_deeper_than_an_alert_is_refused():
    ns = CAP_NS[1:-1]
    deep = "<info>" * 40 + "<event>x</event>" + "</info>" * 40
    xml = f'<alert xmlns="{ns}"><identifier>a</identifier>{deep}</alert>'

    assert warning_from_xml(xml, "u") is None
