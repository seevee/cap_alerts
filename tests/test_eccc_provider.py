"""Tests for ECCC provider — CAP-body parity (description, timestamps, lifecycle)."""

from __future__ import annotations

import asyncio
import logging
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar, Self

import aiohttp
import pytest

from custom_components.cap_alerts.providers import cap as _cap_mod
from custom_components.cap_alerts.providers import cap_content_cache as _cap_cache_mod
from custom_components.cap_alerts.providers import eccc as _eccc_mod

_FIXTURES = Path(__file__).parent / "fixtures"


CAPContentCache = _cap_cache_mod.CAPContentCache
ECCCProvider = _eccc_mod.ECCCProvider
_pick_cap_link = _eccc_mod._pick_cap_link
_parse_georss_polygons = _eccc_mod._parse_georss_polygons
_point_in_polygons = _eccc_mod._point_in_polygons
_parse_cap_alert = _cap_mod.parse_cap_alert
_select_info = _cap_mod.select_info
_select_region_info = _eccc_mod._select_region_info
_location_status = _eccc_mod._location_status
_is_terminal_info = _eccc_mod._is_terminal_info
_resolve_chain_leaves = _cap_mod.resolve_chain_leaves
_bilingual_key = _eccc_mod._bilingual_key
_build_alert_from_cap = _eccc_mod._build_alert_from_cap
_is_marine_eccc = _eccc_mod._is_marine_eccc
_matches_province_sgc = _eccc_mod._matches_province_sgc
_bbox_of_polygons = _eccc_mod._bbox_of_polygons
_province_bbox_intersects = _eccc_mod._province_bbox_intersects
build_alerts_from_cap_docs = _eccc_mod.build_alerts_from_cap_docs
doc_matches_region = _eccc_mod.doc_matches_region
_resolve_feed_urls = _eccc_mod.resolve_feed_urls
_entry_oid = _eccc_mod._entry_oid
_headline_to_event = _eccc_mod._headline_to_event
_best_event_name = _eccc_mod._best_event_name
CAPDoc = _cap_mod.CAPDoc
CAPInfoDoc = _cap_mod.CAPInfoDoc
CAPAreaDoc = _cap_mod.CAPAreaDoc
_dlc_areas = _eccc_mod._dlc_areas
_dlc_status_at = _eccc_mod._dlc_status_at
geometry_from_polygons = _eccc_mod.geometry_from_polygons
geometry_from_shapes = _eccc_mod.geometry_from_shapes
ECCC_TERMINAL_LOCATION_STATUSES = _eccc_mod.ECCC_TERMINAL_LOCATION_STATUSES


from tests.conftest import StubSession  # noqa: E402 — after module setup

# ---------------------------------------------------------------------------
# Fixture loading helpers
# ---------------------------------------------------------------------------


def _fixture(name: str) -> str:
    return (_FIXTURES / name).read_text(encoding="utf-8")


def _atom_xml() -> str:
    return _fixture("eccc_naad_atom.xml")


def _cap_responses() -> dict[str, str]:
    return {
        "https://cap.naad-adna.pelmorex.com/alerts/en_new_1.cap": _fixture(
            "eccc_cap_en_new_1.xml"
        ),
        "https://cap.naad-adna.pelmorex.com/alerts/fr_new_1.cap": _fixture(
            "eccc_cap_fr_new_1.xml"
        ),
        "https://cap.naad-adna.pelmorex.com/alerts/en_update_1.cap": _fixture(
            "eccc_cap_en_update_1.xml"
        ),
        "https://cap.naad-adna.pelmorex.com/alerts/fr_update_1.cap": _fixture(
            "eccc_cap_fr_update_1.xml"
        ),
        # BC entry — in province=ON mode its polygon bbox misses Ontario, so the
        # bbox gate drops it pre-fetch and this response is never requested. In
        # GPS mode it is fetched normally.
        "https://cap.naad-adna.pelmorex.com/alerts/bc_wind_1.cap": _fixture(
            "eccc_cap_bc_wind_1.xml"
        ),
    }


# ---------------------------------------------------------------------------
# Atom namespace helper for building test elements
# ---------------------------------------------------------------------------

from xml.etree.ElementTree import Element, SubElement  # noqa: E402

NS_ATOM = "http://www.w3.org/2005/Atom"
NS_GEORSS = "http://www.georss.org/georss"


def _atom_entry_with_links(
    cap_url: str = "",
    html_url: str = "",
    cap_type: str = "application/cap+xml",
    html_type: str = "text/html",
) -> Element:
    entry = Element(f"{{{NS_ATOM}}}entry")
    if cap_url:
        link = SubElement(entry, f"{{{NS_ATOM}}}link")
        link.set("rel", "alternate")
        link.set("type", cap_type)
        link.set("href", cap_url)
    if html_url:
        link = SubElement(entry, f"{{{NS_ATOM}}}link")
        link.set("rel", "alternate")
        link.set("type", html_type)
        link.set("href", html_url)
    return entry


# ---------------------------------------------------------------------------
# _pick_cap_link tests
# ---------------------------------------------------------------------------


def test_pick_cap_link_prefers_application_cap_xml():
    entry = _atom_entry_with_links(cap_url="https://example.com/alert.cap")
    cap_url, web_url = _pick_cap_link(entry)
    assert cap_url == "https://example.com/alert.cap"
    assert web_url == ""


def test_pick_cap_link_separates_html_alternate_for_web():
    entry = _atom_entry_with_links(
        cap_url="https://example.com/alert.cap",
        html_url="https://example.com/alert.html",
    )
    cap_url, web_url = _pick_cap_link(entry)
    assert cap_url == "https://example.com/alert.cap"
    assert web_url == "https://example.com/alert.html"


def test_pick_cap_link_falls_back_to_extension():
    entry = Element(f"{{{NS_ATOM}}}entry")
    link = SubElement(entry, f"{{{NS_ATOM}}}link")
    link.set("href", "https://example.com/alert.cap")
    link.set("rel", "alternate")

    cap_url, _ = _pick_cap_link(entry)
    assert cap_url == "https://example.com/alert.cap"


def test_pick_cap_link_extension_xml_fallback():
    entry = Element(f"{{{NS_ATOM}}}entry")
    link = SubElement(entry, f"{{{NS_ATOM}}}link")
    link.set("href", "https://example.com/alert.xml")
    link.set("rel", "alternate")

    cap_url, _ = _pick_cap_link(entry)
    assert cap_url == "https://example.com/alert.xml"


# ---------------------------------------------------------------------------
# georss polygon parsing / GPS matching tests
# ---------------------------------------------------------------------------


def _entry_with_polygons(*polygon_texts: str) -> Element:
    """Build an Atom entry carrying one <georss:polygon> per supplied text."""
    entry = Element(f"{{{NS_ATOM}}}entry")
    for text in polygon_texts:
        poly = SubElement(entry, f"{{{NS_GEORSS}}}polygon")
        poly.text = text
    return entry


# Two disjoint squares: A near the origin, B over the Canadian prairies.
# georss text is whitespace-separated "lat lon lat lon ..." pairs.
_POLYGON_A = "0 0 0 1 1 1 1 0 0 0"
_POLYGON_B = "50 -100 50 -99 51 -99 51 -100 50 -100"
# A point inside B only (not A).
_PT_IN_B = (50.5, -99.5)


def test_parse_georss_polygons_returns_all_polygons():
    entry = _entry_with_polygons(_POLYGON_A, _POLYGON_B)
    polygons = _parse_georss_polygons(entry)
    assert len(polygons) == 2


def test_parse_georss_polygons_empty_when_none_present():
    entry = Element(f"{{{NS_ATOM}}}entry")
    assert _parse_georss_polygons(entry) == []


def test_point_in_polygons_matches_a_non_first_polygon():
    """Regression: a point inside the second polygon must match.

    The pre-fix code only inspected the first <georss:polygon>, so an alert
    whose matching area was any polygon other than the first was wrongly
    filtered out.
    """
    lat, lon = _PT_IN_B
    entry = _entry_with_polygons(_POLYGON_A, _POLYGON_B)
    polygons = _parse_georss_polygons(entry)

    assert _point_in_polygons(lat, lon, polygons) is True
    # Demonstrates the old single-polygon behavior would have dropped it.
    assert _point_in_polygons(lat, lon, polygons[:1]) is False


def test_point_in_polygons_false_when_outside_all():
    entry = _entry_with_polygons(_POLYGON_A, _POLYGON_B)
    polygons = _parse_georss_polygons(entry)
    assert _point_in_polygons(10.0, 10.0, polygons) is False


def test_point_in_polygons_false_for_empty():
    assert _point_in_polygons(*_PT_IN_B, []) is False


# ---------------------------------------------------------------------------
# _parse_cap_alert tests
# ---------------------------------------------------------------------------


def test_parse_cap_alert_returns_full_doc():
    xml = _fixture("eccc_cap_en_update_1.xml")
    doc = _parse_cap_alert(xml)
    assert doc is not None
    assert doc.identifier == "urn:oid:2.49.0.1.124.test.2026.UPD.EN"
    assert doc.sender == "CWTO"
    assert doc.sent == "2026-01-15T12:00:00-05:00"
    assert doc.msg_type == "Update"
    assert doc.status == "Actual"
    assert len(doc.infos) == 1
    info = doc.infos[0]
    assert info.language == "en-CA"
    assert info.event == "Freezing Drizzle Advisory"
    assert info.headline == "Freezing Drizzle Advisory continued"
    assert "continues" in info.description
    assert info.expires == "2026-01-15T20:00:00-05:00"
    assert info.event_codes.get("profile:CAP-CP:Event:0.4") == "freezing-drizzle"
    assert info.parameters.get("alertColourLevel") == "Yellow"
    assert len(info.polygons) == 1
    assert info.area_desc == "Ottawa and vicinity"


def test_parse_cap_alert_returns_none_on_malformed_xml():
    doc = _parse_cap_alert("this is not xml <<>>")
    assert doc is None


def test_parse_cap_alert_tolerates_newline_separated_references():
    xml = _fixture("eccc_cap_en_update_1.xml").replace(
        "CWTO,urn:oid:2.49.0.1.124.test.2026.NEW.EN,2026-01-15T08:00:00-05:00",
        "CWTO,urn:oid:2.49.0.1.124.test.2026.NEW.EN,2026-01-15T08:00:00-05:00\n"
        "CWTO,urn:oid:2.49.0.1.124.test.2026.OLD.EN,2026-01-15T06:00:00-05:00",
    )
    doc = _parse_cap_alert(xml)
    assert doc is not None
    assert len(doc.references) == 2
    assert doc.references[0][1] == "urn:oid:2.49.0.1.124.test.2026.NEW.EN"
    assert doc.references[1][1] == "urn:oid:2.49.0.1.124.test.2026.OLD.EN"


# ---------------------------------------------------------------------------
# _resolve_chain_leaves tests
# ---------------------------------------------------------------------------


def test_resolve_chain_leaves_drops_superseded_new():
    new_doc = CAPDoc(
        identifier="urn:test.NEW",
        sent="2026-01-15T08:00:00-05:00",
    )
    upd_doc = CAPDoc(
        identifier="urn:test.UPD",
        sent="2026-01-15T12:00:00-05:00",
        references=[("CWTO", "urn:test.NEW", "2026-01-15T08:00:00-05:00")],
    )
    leaves = _resolve_chain_leaves([new_doc, upd_doc])
    assert len(leaves) == 1
    assert leaves[0].identifier == "urn:test.UPD"


def test_resolve_chain_leaves_keeps_unsuperseded_new():
    new_doc = CAPDoc(
        identifier="urn:test.NEW",
        sent="2026-01-15T08:00:00-05:00",
    )
    leaves = _resolve_chain_leaves([new_doc])
    assert len(leaves) == 1
    assert leaves[0].identifier == "urn:test.NEW"


def test_resolve_chain_leaves_returns_all_when_no_references():
    doc_a = CAPDoc(identifier="urn:test.A", sent="2026-01-15T08:00:00-05:00")
    doc_b = CAPDoc(identifier="urn:test.B", sent="2026-01-15T09:00:00-05:00")
    leaves = _resolve_chain_leaves([doc_a, doc_b])
    assert len(leaves) == 2


# ---------------------------------------------------------------------------
# _bilingual_key tests
# ---------------------------------------------------------------------------


def _make_key_doc_info(
    sender: str = "CWTO",
    sent: str = "2026-01-15T12:00:00-05:00",
    event_code: str = "freezing-drizzle",
    polygon: list | None = None,
    area_desc: str = "",
) -> tuple[CAPDoc, CAPInfoDoc]:
    doc = CAPDoc(sender=sender, sent=sent)
    info = CAPInfoDoc(
        event_codes={"profile:CAP-CP:Event:0.4": event_code} if event_code else {},
        area_desc=area_desc,
    )
    if polygon is not None:
        info.polygons = [polygon]
    return doc, info


def test_bilingual_key_groups_en_fr_siblings():
    polygon = [
        [-76.0, 45.0],
        [-75.5, 45.0],
        [-75.5, 45.5],
        [-76.0, 45.5],
        [-76.0, 45.0],
    ]
    doc_en = CAPDoc(sender="CWTO", sent="2026-01-15T12:00:00-05:00")
    info_en = CAPInfoDoc(
        language="en-CA",
        event_codes={"profile:CAP-CP:Event:0.4": "freezing-drizzle"},
        polygons=[polygon],
    )
    doc_fr = CAPDoc(sender="CWTO", sent="2026-01-15T12:00:00-05:00")
    info_fr = CAPInfoDoc(
        language="fr-CA",
        event_codes={"profile:CAP-CP:Event:0.4": "freezing-drizzle"},
        polygons=[polygon],
    )
    assert _bilingual_key(doc_en, info_en) == _bilingual_key(doc_fr, info_fr)


def test_bilingual_key_distinct_for_different_polygon():
    polygon_a = [
        [-76.0, 45.0],
        [-75.5, 45.0],
        [-75.5, 45.5],
        [-76.0, 45.5],
        [-76.0, 45.0],
    ]
    polygon_b = [
        [-77.0, 45.0],
        [-76.5, 45.0],
        [-76.5, 45.5],
        [-77.0, 45.5],
        [-77.0, 45.0],
    ]
    doc, info_a = _make_key_doc_info(polygon=polygon_a)
    _, info_b = _make_key_doc_info(polygon=polygon_b)
    info_b.event_codes = info_a.event_codes.copy()
    assert _bilingual_key(doc, info_a) != _bilingual_key(doc, info_b)


def test_bilingual_key_distinct_for_different_event_code():
    polygon = [
        [-76.0, 45.0],
        [-75.5, 45.0],
        [-75.5, 45.5],
        [-76.0, 45.5],
        [-76.0, 45.0],
    ]
    doc_a, info_a = _make_key_doc_info(event_code="freezing-drizzle", polygon=polygon)
    doc_b, info_b = _make_key_doc_info(event_code="blizzard", polygon=polygon)
    assert _bilingual_key(doc_a, info_a) != _bilingual_key(doc_b, info_b)


# ---------------------------------------------------------------------------
# _build_alert_from_cap tests
# ---------------------------------------------------------------------------


def _make_alert_from_update_fixture() -> Any:
    xml = _fixture("eccc_cap_en_update_1.xml")
    doc = _parse_cap_alert(xml)
    assert doc is not None
    info = _select_info(doc, "en-CA")
    atom_metadata = {"atom_id": "https://example.com/atom-id", "language": "en-CA"}
    alert_id = _bilingual_key(doc, info)
    return _build_alert_from_cap(
        doc, info, atom_metadata, "https://html.fallback/", alert_id
    )


def test_build_alert_from_cap_populates_all_fields():
    alert = _make_alert_from_update_fixture()
    assert alert.identifier == "urn:oid:2.49.0.1.124.test.2026.UPD.EN"
    assert alert.sender == "CWTO"
    assert alert.sender_name == "Environment and Climate Change Canada"
    assert alert.event == "Freezing Drizzle Advisory"
    assert alert.msg_type == "Update"
    assert alert.sent == "2026-01-15T12:00:00-05:00"
    assert alert.effective == "2026-01-15T12:00:00-05:00"
    assert alert.onset == "2026-01-15T13:00:00-05:00"
    assert alert.expires == "2026-01-15T20:00:00-05:00"
    assert alert.headline == "Freezing Drizzle Advisory continued"
    assert "continues" in alert.description
    assert alert.instruction is not None and "outdoors" in alert.instruction
    assert alert.web == "https://www.weather.gc.ca/warnings/alert_en.html"
    assert alert.area_desc == "Ottawa and vicinity"
    assert alert.geometry is not None
    assert alert.geometry["type"] == "Polygon"
    assert alert.provider == "eccc"


def test_build_alert_from_cap_populates_geocode_clc():
    # CLC area geocode (layer:EC-MSC-SMC:1.0:CLC in the body) is carried onto
    # the alert. Ottawa is a land zone -> province-numbered prefix (07), not
    # marine ("00").
    alert = _make_alert_from_update_fixture()
    assert alert.geocodes["CLC"] == ("071100",)


def test_build_alert_from_cap_populates_full_geocode_container():
    # Every area geocode scheme in the CAP body is surfaced. Both of ECCC's
    # carry a version in their valueName, so both publish under their canonical
    # short name — CLC and the StatCan SGC code that province filtering matches.
    alert = _make_alert_from_update_fixture()
    assert alert.geocodes == {
        "CLC": ("071100",),
        "SGC": ("3506008",),
    }


def test_build_alert_from_cap_populates_geocode_sgc():
    # 35 = Ontario; inspectable from the entity attributes through the
    # container that publishes it, under the canonical short name.
    alert = _make_alert_from_update_fixture()
    assert alert.geocodes["SGC"] == ("3506008",)
    attrs = alert.to_attributes()
    assert attrs["geocodes"]["SGC"] == ["3506008"]
    assert "geocode_sgc" not in attrs


def test_build_alert_from_cap_geocode_sgc_absent_stays_sparse():
    # The marine fixture carries CLC only -> no SGC scheme in the container.
    xml = _fixture("eccc_cap_en_marine.xml")
    doc = _parse_cap_alert(xml)
    assert doc is not None
    info = _select_info(doc, "en-CA")
    alert = _build_alert_from_cap(
        doc, info, {"atom_id": "", "language": "en-CA"}, "", _bilingual_key(doc, info)
    )
    assert "SGC" not in alert.geocodes
    assert "SGC" not in alert.to_attributes()["geocodes"]


def test_build_alert_from_cap_geocode_clc_empty_when_absent():
    # No CLC geocode in the SPS fixture -> no CLC scheme in the container.
    xml = _fixture("eccc_cap_en_sps.xml")
    doc = _parse_cap_alert(xml)
    assert doc is not None
    info = _select_info(doc, "en-CA")
    alert = _build_alert_from_cap(
        doc, info, {"atom_id": "", "language": "en-CA"}, "", _bilingual_key(doc, info)
    )
    assert "CLC" not in alert.geocodes


def test_is_marine_eccc_true_for_water_zone_prefix():
    assert _is_marine_eccc(("004310",)) is True
    assert _is_marine_eccc(("071100", "004410")) is True


def test_is_marine_eccc_false_for_land_and_empty():
    assert _is_marine_eccc(("071100",)) is False
    assert _is_marine_eccc(()) is False


def test_build_alert_from_cap_marine_zone_sets_is_marine():
    # CLC "004310" (Lake Ontario) is a water zone -> is_marine True, and the
    # CLC geocode is carried onto the alert.
    xml = _fixture("eccc_cap_en_marine.xml")
    doc = _parse_cap_alert(xml)
    assert doc is not None
    info = _select_info(doc, "en-CA")
    alert = _build_alert_from_cap(
        doc, info, {"atom_id": "", "language": "en-CA"}, "", _bilingual_key(doc, info)
    )
    assert alert.geocodes["CLC"] == ("004310",)
    assert alert.is_marine is True
    # Surfaced as an attribute only when True.
    assert alert.to_attributes().get("is_marine") is True


def test_build_alert_from_cap_land_zone_not_marine():
    # Ottawa land update fixture (CLC "071100") -> is_marine False, and the
    # attribute is omitted entirely.
    alert = _make_alert_from_update_fixture()
    assert alert.is_marine is False
    assert "is_marine" not in alert.to_attributes()


def test_build_alert_from_cap_routes_eventcode_to_parameters():
    alert = _make_alert_from_update_fixture()
    # CAP-CP event codes land in parameters under their valueName, the one
    # slot every provider's codes share (#292).
    assert alert.parameters is not None
    assert alert.parameters.get("profile:CAP-CP:Event:0.4") == "freezing-drizzle"
    assert alert.parameters.get("alertColourLevel") == "Yellow"


def test_build_alert_from_cap_uses_first_category():
    xml = _fixture("eccc_cap_en_new_1.xml")
    doc = _parse_cap_alert(xml)
    assert doc is not None
    info = _select_info(doc, "en-CA")
    alert = _build_alert_from_cap(
        doc, info, {"atom_id": "", "language": "en-CA"}, "", _bilingual_key(doc, info)
    )
    assert alert.category == "Met"


def test_build_alert_from_cap_uses_fallback_web_when_no_info_web():
    xml = _fixture("eccc_cap_en_new_1.xml")
    doc = _parse_cap_alert(xml)
    assert doc is not None
    info = _select_info(doc, "en-CA")
    # Remove the web field
    info.web = ""
    alert = _build_alert_from_cap(
        doc,
        info,
        {"atom_id": "", "language": "en-CA"},
        "https://fallback.url/",
        _bilingual_key(doc, info),
    )
    assert alert.web == "https://fallback.url/"


def test_build_alert_from_cap_references_populated():
    alert = _make_alert_from_update_fixture()
    assert "urn:oid:2.49.0.1.124.test.2026.NEW.EN" in alert.references


# ---------------------------------------------------------------------------
# _headline_to_event / _best_event_name tests
# ---------------------------------------------------------------------------


def test_headline_to_event_strips_in_effect():
    assert (
        _headline_to_event("Special Weather Statement in effect")
        == "Special Weather Statement"
    )


def test_headline_to_event_strips_in_effect_for_area():
    result = _headline_to_event("Special Weather Statement in effect for James Bay")
    assert result == "Special Weather Statement"


def test_headline_to_event_strips_continued():
    assert (
        _headline_to_event("Freezing Drizzle Advisory continued")
        == "Freezing Drizzle Advisory"
    )


def test_headline_to_event_strips_french_en_vigueur():
    result = _headline_to_event("Bulletin météorologique spécial en vigueur")
    assert result == "Bulletin météorologique spécial"


def test_headline_to_event_strips_french_en_vigueur_pour():
    result = _headline_to_event(
        "Bulletin météorologique spécial en vigueur pour la Baie James"
    )
    assert result == "Bulletin météorologique spécial"


def test_headline_to_event_returns_full_string_when_no_suffix_matches():
    assert _headline_to_event("Some Unknown Headline") == "Some Unknown Headline"


def test_headline_to_event_strips_trailing_hyphen_from_colour_warning():
    assert (
        _headline_to_event("Yellow Warning - Wind - in effect")
        == "Yellow Warning - Wind"
    )


def test_headline_to_event_strips_trailing_hyphen_french():
    assert (
        _headline_to_event("avertissement jaune - vent - en vigueur")
        == "avertissement jaune - vent"
    )


def test_best_event_name_prefers_alert_name_parameter():
    # ECCC's canonical event name is in the CAP parameter — it has no status
    # suffix and no leftover separators, so we should prefer it over headline.
    result = _best_event_name(
        "wind",
        "yellow warning - wind - in effect",
        atom_title="yellow warning - wind - in effect",
        parameters={"layer:EC-MSC-SMC:1.0:Alert_Name": "yellow warning - wind"},
    )
    assert result == "Yellow Warning - Wind"


def test_best_event_name_alert_name_parameter_preserves_proper_case():
    result = _best_event_name(
        "",
        "",
        parameters={"layer:EC-MSC-SMC:1.0:Alert_Name": "Tornado Warning"},
    )
    assert result == "Tornado Warning"


def test_best_event_name_v1_1_alert_name_wins_over_v1_0():
    # When both layer versions are present we prefer 1.1.
    result = _best_event_name(
        "",
        "",
        parameters={
            "layer:EC-MSC-SMC:1.0:Alert_Name": "stale name",
            "layer:EC-MSC-SMC:1.1:Alert_Name": "fresh name",
        },
    )
    assert result == "Fresh Name"


def test_best_event_name_falls_back_to_headline_when_parameter_missing():
    # No Alert_Name parameter — existing headline path still works.
    result = _best_event_name(
        "weather",
        "Special Weather Statement in effect",
        parameters={"some:other:param": "value"},
    )
    assert result == "Special Weather Statement"


def test_best_event_name_extracts_from_headline_for_generic_weather():
    result = _best_event_name("weather", "Special Weather Statement in effect")
    assert result == "Special Weather Statement"


def test_best_event_name_preserves_specific_event():
    result = _best_event_name(
        "Freezing Drizzle Advisory", "Freezing Drizzle Advisory in effect"
    )
    assert result == "Freezing Drizzle Advisory"


def test_best_event_name_title_cases_event_when_no_headline():
    # With no headline or atom title to recover from, title-case the raw event.
    assert _best_event_name("weather", "") == "Weather"


def test_best_event_name_extracts_from_headline_for_lowercase_event():
    # ECCC <event> may be "special weather statement" (all-lowercase); headline has proper casing.
    result = _best_event_name(
        "special weather statement",
        "Special Weather Statement in effect for James Bay",
    )
    assert result == "Special Weather Statement"


def test_best_event_name_prefers_atom_title_when_cap_body_is_lowercase():
    # Live ECCC sometimes returns lowercase CAP <event> AND <headline>;
    # only the parent Atom <title> carries proper casing.
    result = _best_event_name(
        "special weather statement",
        "special weather statement in effect",
        atom_title="Special Weather Statement in effect",
    )
    assert result == "Special Weather Statement"


def test_best_event_name_title_cases_when_all_lowercase():
    # Production ECCC: Atom title, headline, and event all lowercase.
    # We title-case the suffix-stripped headline as a last resort.
    result = _best_event_name(
        "special weather statement",
        "special weather statement in effect",
        atom_title="special weather statement in effect for james bay",
    )
    # The headline-suffix stripper finds " in effect for " and strips it,
    # then we title-case the remainder.
    assert result == "Special Weather Statement"


def test_best_event_name_title_cases_event_only():
    # No headline, no atom title — title-case the raw event.
    assert (
        _best_event_name("special weather statement", "", "")
        == "Special Weather Statement"
    )


def test_build_alert_from_cap_derives_sps_event_from_headline():
    xml = _fixture("eccc_cap_en_sps.xml")
    doc = _parse_cap_alert(xml)
    assert doc is not None
    info = _select_info(doc, "en-CA")
    assert info.event == "weather"
    assert info.headline == "Special Weather Statement in effect"
    alert = _build_alert_from_cap(
        doc, info, {"atom_id": "", "language": "en-CA"}, "", _bilingual_key(doc, info)
    )
    assert alert.event == "Special Weather Statement"


# ---------------------------------------------------------------------------
# Full provider flow test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_eccc_provider_full_flow():
    """Four CAP entries (NEW+UPDATE × en/fr) → one merged bilingual alert."""
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
        **_cap_responses(),
    }
    session = StubSession(responses)
    cache = CAPContentCache()
    config = {"province": "ON"}
    options = {"language": "en-CA", "feed_source": "alertready"}

    provider = ECCCProvider()
    alerts = await provider.async_fetch(
        session, config, options, cap_content_cache=cache
    )

    assert len(alerts) == 1
    alert = alerts[0]

    # CAP-body fields
    assert alert.event == "Freezing Drizzle Advisory"
    assert alert.msg_type == "Update"
    assert alert.sent == "2026-01-15T12:00:00-05:00"
    assert alert.expires == "2026-01-15T20:00:00-05:00"
    assert alert.headline == "Freezing Drizzle Advisory continued"
    assert "continues" in alert.description
    assert alert.parameters is not None
    assert alert.parameters.get("profile:CAP-CP:Event:0.4") == "freezing-drizzle"
    # Bilingual alt fields (fr-CA sibling merged)
    assert alert.headline_alt != ""
    assert "maintenu" in alert.headline_alt or "verglaçante" in alert.headline_alt
    assert alert.language == "en-CA"
    assert alert.language_alt == "fr-CA"
    # The sibling's event name rides along so a French-presented alert can
    # still be classified for an icon (#91).
    assert alert.event_alt != ""


@pytest.mark.asyncio
async def test_eccc_provider_filters_expired_alert():
    """CAP expires in the past → normalize tags phase=expired."""
    from custom_components.cap_alerts.normalize import normalize_alerts

    # Create a CAP file with past expires
    xml_expired = _fixture("eccc_cap_en_update_1.xml").replace(
        "<expires>2026-01-15T20:00:00-05:00</expires>",
        "<expires>2020-01-01T00:00:00+00:00</expires>",
    )
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
        "https://cap.naad-adna.pelmorex.com/alerts/en_new_1.cap": _fixture(
            "eccc_cap_en_new_1.xml"
        ),
        "https://cap.naad-adna.pelmorex.com/alerts/fr_new_1.cap": _fixture(
            "eccc_cap_fr_new_1.xml"
        ),
        "https://cap.naad-adna.pelmorex.com/alerts/en_update_1.cap": xml_expired,
        "https://cap.naad-adna.pelmorex.com/alerts/fr_update_1.cap": _fixture(
            "eccc_cap_fr_update_1.xml"
        ).replace(
            "<expires>2026-01-15T20:00:00-05:00</expires>",
            "<expires>2020-01-01T00:00:00+00:00</expires>",
        ),
    }
    session = StubSession(responses)
    provider = ECCCProvider()
    alerts = await provider.async_fetch(
        session, {"province": "ON"}, {"language": "en-CA", "feed_source": "alertready"}
    )

    normalized = normalize_alerts(alerts)
    assert len(normalized) == 1
    assert normalized[0].phase == "expired"


@pytest.mark.asyncio
async def test_eccc_provider_skips_an_entry_whose_body_fails(caplog):
    """CAP fetch 404s → the entry is skipped for the poll in GPS mode too (#370).

    GPS mode used to surface a metadata-only alert built from the Atom envelope.
    It needed its own id, so the real alert arrived beside it on the next good
    poll and the stand-in, with no expiry, was retained indefinitely.
    """
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
        "https://cap.naad-adna.pelmorex.com/alerts/en_new_1.cap": (404, ""),
        "https://cap.naad-adna.pelmorex.com/alerts/fr_new_1.cap": (404, ""),
        "https://cap.naad-adna.pelmorex.com/alerts/en_update_1.cap": (404, ""),
        "https://cap.naad-adna.pelmorex.com/alerts/fr_update_1.cap": (404, ""),
    }
    session = StubSession(responses)
    # GPS point inside the Ottawa entries' envelope polygon (lat 45–45.5, lon -76 to -75.5)
    with caplog.at_level(logging.WARNING):
        alerts = await ECCCProvider().async_fetch(
            session,
            {"gps_loc": "45.2,-75.7"},
            {"language": "en-CA", "feed_source": "alertready"},
        )
    assert alerts == []
    assert "skipped this poll" in caplog.text


@pytest.mark.asyncio
async def test_eccc_provider_filters_test_status():
    """Status=Test entry is dropped before any CAP fetch."""
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
        **_cap_responses(),
    }
    session = StubSession(responses)
    provider = ECCCProvider()
    alerts = await provider.async_fetch(
        session, {"province": "ON"}, {"language": "en-CA", "feed_source": "alertready"}
    )
    # Test entry should not appear; only the ON freezing drizzle series
    assert all(alert.area_desc != "" for alert in alerts)
    # The test entry's event would be "test alert"
    assert not any("test alert" in (a.event or "").lower() for a in alerts)


@pytest.mark.asyncio
async def test_eccc_provider_filters_foreign_province():
    """BC entry is dropped pre-fetch by the bbox gate; its CAP body is never fetched."""
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
        **_cap_responses(),
    }
    session = StubSession(responses)
    provider = ECCCProvider()
    alerts = await provider.async_fetch(
        session, {"province": "ON"}, {"language": "en-CA", "feed_source": "alertready"}
    )
    assert not any("Vancouver" in (a.area_desc or "") for a in alerts)
    # Positive side: the in-province ON alert survives.
    assert any("Ottawa" in (a.area_desc or "") for a in alerts)
    # The BC entry's bbox misses Ontario, so its CAP body is never requested,
    # while the in-province Ottawa CAP bodies are.
    assert (
        "https://cap.naad-adna.pelmorex.com/alerts/bc_wind_1.cap"
        not in session.requested
    )
    assert "https://cap.naad-adna.pelmorex.com/alerts/en_new_1.cap" in session.requested


@pytest.mark.asyncio
async def test_eccc_provider_raises_on_persistently_truncated_feed(monkeypatch):
    """A feed body missing </feed> on every attempt raises ProviderError, not ParseError.

    Simulates istio-envoy terminating the ~7 MB chunked stream early: aiohttp
    returns a partial body without raising, so the guard must catch it. The
    fetch retries the bounded number of times, then fails cleanly.
    """
    monkeypatch.setattr(_eccc_mod, "_FEED_RETRY_BACKOFF_S", 0)
    truncated = _atom_xml()[: len(_atom_xml()) // 2]
    responses: dict[str, Any] = {"https://rss.alertready.ca/": truncated}
    session = StubSession(responses)
    provider = ECCCProvider()

    with pytest.raises(_eccc_mod.ProviderError, match="truncated feed response"):
        await provider.async_fetch(
            session,
            {"province": "ON"},
            {"language": "en-CA", "feed_source": "alertready"},
        )

    # Retried the full budget; no CAP bodies fetched on a never-parseable feed.
    assert (
        session.requested.count("https://rss.alertready.ca/")
        == _eccc_mod._FEED_FETCH_ATTEMPTS
    )
    assert not any(".cap" in url for url in session.requested)


# An internal entity: defusedxml raises EntitiesForbidden, a DefusedXmlException
# (a ValueError), not ET.ParseError, so a handler for the latter misses it (#372).
_ENTITY_DOC = (
    '<?xml version="1.0"?><!DOCTYPE feed [<!ENTITY e "x">]>'
    '<feed xmlns="http://www.w3.org/2005/Atom">&e;</feed>'
)


@pytest.mark.asyncio
async def test_eccc_feed_with_an_internal_entity_is_retried_then_a_provider_error(
    monkeypatch,
):
    """Ends in </feed>, so it passes the truncation guard and reaches the parser."""
    monkeypatch.setattr(_eccc_mod, "_FEED_RETRY_BACKOFF_S", 0)
    session = StubSession({"https://rss.alertready.ca/": _ENTITY_DOC})
    with pytest.raises(_eccc_mod.ProviderError, match="failed to parse Atom feed"):
        await ECCCProvider().async_fetch(
            session,
            {"province": "ON"},
            {"language": "en-CA", "feed_source": "alertready"},
        )
    assert (
        session.requested.count("https://rss.alertready.ca/")
        == _eccc_mod._FEED_FETCH_ATTEMPTS
    )


@pytest.mark.asyncio
async def test_eccc_feed_retries_an_undecodable_body(monkeypatch):
    """A stream cut mid-character fails resp.text() before the truncation guard
    sees it; it is retried like a truncation, then succeeds (#371)."""
    monkeypatch.setattr(_eccc_mod, "_FEED_RETRY_BACKOFF_S", 0)
    feed = "https://rss.alertready.ca/"
    session = StubSession(
        {feed: [(200, _atom_xml().encode()[:-3] + b"\xe9"), _atom_xml()]}
    )
    root = await ECCCProvider()._fetch_one_feed(session, "alertready", feed)  # type: ignore[arg-type]
    assert root is not None
    assert session.requested.count(feed) == 2


@pytest.mark.asyncio
async def test_eccc_feed_persistently_undecodable_is_a_provider_error(monkeypatch):
    monkeypatch.setattr(_eccc_mod, "_FEED_RETRY_BACKOFF_S", 0)
    feed = "https://rss.alertready.ca/"
    session = StubSession({feed: (200, _LATIN1)})
    with pytest.raises(_eccc_mod.ProviderError, match="undecodable feed body"):
        await ECCCProvider()._fetch_one_feed(session, "alertready", feed)  # type: ignore[arg-type]
    assert session.requested.count(feed) == _eccc_mod._FEED_FETCH_ATTEMPTS


@pytest.mark.asyncio
async def test_eccc_provider_retries_then_succeeds_on_truncated_feed(monkeypatch):
    """A single truncated feed response recovers on retry within the same poll."""
    monkeypatch.setattr(_eccc_mod, "_FEED_RETRY_BACKOFF_S", 0)
    truncated = _atom_xml()[: len(_atom_xml()) // 2]
    responses: dict[str, Any] = {
        # First GET truncated, second GET complete → parses on attempt 2.
        "https://rss.alertready.ca/": [truncated, _atom_xml()],
        **_cap_responses(),
    }
    session = StubSession(responses)
    provider = ECCCProvider()

    alerts = await provider.async_fetch(
        session, {"province": "ON"}, {"language": "en-CA", "feed_source": "alertready"}
    )

    # Recovered to the same result as the clean full-flow case.
    assert len(alerts) == 1
    assert alerts[0].event == "Freezing Drizzle Advisory"
    # Feed fetched exactly twice (one retry), then CAP bodies proceed normally.
    assert session.requested.count("https://rss.alertready.ca/") == 2


def _feed_request_headers(session: StubSession, url: str) -> list[Any]:
    """The request headers of each GET of ``url``, in call order."""
    return [
        headers
        for requested, headers in zip(session.requested, session.request_headers)
        if requested == url
    ]


@pytest.mark.asyncio
async def test_eccc_feed_conditional_get_304_reuses_cached_body():
    """A stored ETag is revalidated with If-None-Match; 304 replays the cached body."""
    feed_url = "https://rss.alertready.ca/"
    responses: dict[str, Any] = {
        feed_url: [(200, _atom_xml(), {"ETag": '"v1"'}), (304, "")],
        **_cap_responses(),
    }
    session = StubSession(responses)
    provider = ECCCProvider()
    config = {"province": "ON"}
    options = {"language": "en-CA", "feed_source": "alertready"}

    first = await provider.async_fetch(session, config, options)
    second = await provider.async_fetch(session, config, options)

    # The 304 poll produced the same alerts as the 200 that seeded the cache.
    assert [a.id for a in second] == [a.id for a in first]
    assert len(second) == 1
    # First GET was unconditional; the second carried the stored ETag.
    assert _feed_request_headers(session, feed_url) == [
        None,
        {"If-None-Match": '"v1"'},
    ]


@pytest.mark.asyncio
async def test_eccc_feed_without_etag_polls_unconditionally():
    """A host that serves no ETag keeps getting plain GETs — nothing to revalidate."""
    feed_url = "https://rss.alertready.ca/"
    responses: dict[str, Any] = {feed_url: _atom_xml(), **_cap_responses()}
    session = StubSession(responses)
    provider = ECCCProvider()
    config = {"province": "ON"}
    options = {"language": "en-CA", "feed_source": "alertready"}

    await provider.async_fetch(session, config, options)
    await provider.async_fetch(session, config, options)

    assert _feed_request_headers(session, feed_url) == [None, None]


@pytest.mark.asyncio
async def test_eccc_feed_truncated_response_retries_into_304(monkeypatch):
    """A truncated 200 leaves the cache intact, so the in-poll retry can 304 to it.

    The truncated body's fresh ETag must NOT be stored — only a body that
    parsed is safe to replay on a later 304.
    """
    monkeypatch.setattr(_eccc_mod, "_FEED_RETRY_BACKOFF_S", 0)
    feed_url = "https://rss.alertready.ca/"
    truncated = _atom_xml()[: len(_atom_xml()) // 2]
    responses: dict[str, Any] = {
        feed_url: [
            (200, _atom_xml(), {"ETag": '"v1"'}),
            (200, truncated, {"ETag": '"v2"'}),
            (304, ""),
        ],
        **_cap_responses(),
    }
    session = StubSession(responses)
    provider = ECCCProvider()
    config = {"province": "ON"}
    options = {"language": "en-CA", "feed_source": "alertready"}

    first = await provider.async_fetch(session, config, options)
    second = await provider.async_fetch(session, config, options)

    # Poll 2: attempt 1 truncated, attempt 2 revalidated to the v1 body.
    assert [a.id for a in second] == [a.id for a in first]
    assert session.requested.count(feed_url) == 3
    # The cache still holds v1 — the truncated v2 response never replaced it.
    assert _eccc_mod._shared_feeds(session).conditional["alertready"][0] == '"v1"'


# --- One index download shared by the entries on a session (#420) ---

_FEED = "https://rss.alertready.ca/"
_ON = ({"province": "ON"}, {"language": "en-CA", "feed_source": "alertready"})


class _HeldFeedSession(StubSession):
    """A StubSession whose GET of the feed waits until the test opens ``gate``."""

    def __init__(self, responses: dict[str, Any]) -> None:
        super().__init__(responses)
        self.gate = asyncio.Event()
        self.entered = asyncio.Event()

    def get(self, url: str, **kwargs: Any) -> Any:
        ctx = super().get(url, **kwargs)
        return _HeldFeed(ctx, self) if url == _FEED else ctx


class _HeldFeed:
    def __init__(self, ctx: Any, session: _HeldFeedSession) -> None:
        self._ctx = ctx
        self._session = session

    async def __aenter__(self) -> Any:
        self._session.entered.set()
        await self._session.gate.wait()
        return await self._ctx.__aenter__()

    async def __aexit__(self, *exc: object) -> Any:
        return await self._ctx.__aexit__(*exc)


async def _second_caller_waiting(
    session: _HeldFeedSession, second: asyncio.Task
) -> None:
    """Let ``second`` run until it is parked on the first caller's download."""
    await session.entered.wait()
    for _ in range(5):
        await asyncio.sleep(0)
    assert not second.done()


@pytest.mark.asyncio
async def test_eccc_entries_fetching_together_share_one_feed_download(monkeypatch):
    """Two entries whose fetches overlap make one feed request, parse it once,
    and both get alerts."""
    parses: list[int] = []
    real_parse = _eccc_mod._parse_feed

    def parse(text: str) -> Any:
        parses.append(len(text))
        return real_parse(text)

    monkeypatch.setattr(_eccc_mod, "_parse_feed", parse)
    session = _HeldFeedSession({_FEED: _atom_xml(), **_cap_responses()})
    first = asyncio.create_task(ECCCProvider().async_fetch(session, *_ON))
    await session.entered.wait()
    second = asyncio.create_task(ECCCProvider().async_fetch(session, *_ON))
    await _second_caller_waiting(session, second)
    session.gate.set()

    alerts_a, alerts_b = await asyncio.gather(first, second)

    assert session.requested.count(_FEED) == 1
    assert len(parses) == 1
    assert [a.id for a in alerts_a] == [a.id for a in alerts_b]
    assert len(alerts_a) == 1


@pytest.mark.asyncio
async def test_eccc_entry_fetching_later_revalidates_with_the_shared_etag():
    """After the download ends, another entry's fetch is a conditional GET
    against the validators the first one stored."""
    session = StubSession(
        {
            _FEED: [(200, _atom_xml(), {"ETag": '"v1"'}), (304, "")],
            **_cap_responses(),
        }
    )
    first = await ECCCProvider().async_fetch(session, *_ON)
    second = await ECCCProvider().async_fetch(session, *_ON)

    assert [a.id for a in second] == [a.id for a in first]
    assert _feed_request_headers(session, _FEED) == [None, {"If-None-Match": '"v1"'}]


@pytest.mark.asyncio
async def test_eccc_feed_state_is_not_shared_across_sessions():
    """Another session is another Home Assistant instance: nothing carries over."""
    responses = {_FEED: (200, _atom_xml(), {"ETag": '"v1"'}), **_cap_responses()}
    one, two = StubSession(dict(responses)), StubSession(dict(responses))
    await ECCCProvider().async_fetch(one, *_ON)
    await ECCCProvider().async_fetch(two, *_ON)

    assert _feed_request_headers(two, _FEED) == [None]


@pytest.mark.asyncio
async def test_eccc_shared_feed_failure_reaches_every_waiting_entry(monkeypatch):
    """The waiter gets the downloader's error without spending its own attempts."""
    monkeypatch.setattr(_eccc_mod, "_FEED_RETRY_BACKOFF_S", 0)
    session = _HeldFeedSession({_FEED: _atom_xml()[: len(_atom_xml()) // 2]})
    first = asyncio.create_task(ECCCProvider().async_fetch(session, *_ON))
    await session.entered.wait()
    second = asyncio.create_task(ECCCProvider().async_fetch(session, *_ON))
    await _second_caller_waiting(session, second)
    session.gate.set()

    results = await asyncio.gather(first, second, return_exceptions=True)

    for result in results:
        assert isinstance(result, _eccc_mod.ProviderError)
        assert "truncated feed response" in str(result)
    assert session.requested.count(_FEED) == _eccc_mod._FEED_FETCH_ATTEMPTS
    # Nothing left in flight: the next fetch asks the host again.
    assert not _eccc_mod._shared_feeds(session).inflight


@pytest.mark.asyncio
async def test_eccc_cancelled_download_fails_the_waiter_and_clears_for_a_retry():
    """The downloading entry is cancelled (its timeout, an unload): the entry
    waiting on it fails this cycle, and its next fetch downloads for itself."""
    session = _HeldFeedSession({_FEED: _atom_xml(), **_cap_responses()})
    waiter = ECCCProvider()
    first = asyncio.create_task(ECCCProvider().async_fetch(session, *_ON))
    await session.entered.wait()
    second = asyncio.create_task(waiter.async_fetch(session, *_ON))
    await _second_caller_waiting(session, second)

    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    with pytest.raises(_eccc_mod.ProviderError, match="was cancelled"):
        # Bounded: an entry downloading for itself would sit on the held feed.
        async with asyncio.timeout(2):
            await second

    session.gate.set()
    alerts = await waiter.async_fetch(session, *_ON)
    assert len(alerts) == 1
    assert session.requested.count(_FEED) == 2


@pytest.mark.asyncio
async def test_eccc_cancelled_waiter_leaves_the_shared_download_running():
    session = _HeldFeedSession({_FEED: _atom_xml(), **_cap_responses()})
    first = asyncio.create_task(ECCCProvider().async_fetch(session, *_ON))
    await session.entered.wait()
    second = asyncio.create_task(ECCCProvider().async_fetch(session, *_ON))
    await _second_caller_waiting(session, second)

    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second
    session.gate.set()

    assert len(await first) == 1
    assert session.requested.count(_FEED) == 1


def test_matches_province_sgc():
    """SGC location prefix decides province; unknown codes and missing key fail."""
    on = {"profile:CAP-CP:Location:0.3": ("3506008", "3558090")}
    bc = {"profile:CAP-CP:Location:0.3": ("5900010",)}
    assert _matches_province_sgc(on, "ON") is True
    assert _matches_province_sgc(on, "on") is True  # case-insensitive
    assert _matches_province_sgc(on, "BC") is False
    assert _matches_province_sgc(bc, "ON") is False
    # No SGC geocode present → no match
    assert _matches_province_sgc({"SAME": ("012345",)}, "ON") is False
    # Unrecognised province code → no match (never matches everything)
    assert _matches_province_sgc(on, "ZZ") is False


# Ontario (Ottawa-ish) and BC (Vancouver Island-ish) rings, [lon, lat] pairs.
_ON_RING = [[-76.0, 45.0], [-75.5, 45.0], [-75.5, 45.5], [-76.0, 45.5], [-76.0, 45.0]]
_BC_RING = [
    [-125.0, 48.0],
    [-123.0, 48.0],
    [-123.0, 50.0],
    [-125.0, 50.0],
    [-125.0, 48.0],
]


def test_bbox_of_polygons_single_ring():
    assert _bbox_of_polygons([_ON_RING]) == (-76.0, 45.0, -75.5, 45.5)


def test_bbox_of_polygons_multiple_rings_unions():
    assert _bbox_of_polygons([_ON_RING, _BC_RING]) == (-125.0, 45.0, -75.5, 50.0)


def test_bbox_of_polygons_empty_is_none():
    assert _bbox_of_polygons([]) is None
    assert _bbox_of_polygons([[]]) is None


def test_province_bbox_intersects_in_province():
    assert _province_bbox_intersects([_ON_RING], "ON") is True


def test_province_bbox_intersects_foreign_province():
    assert _province_bbox_intersects([_BC_RING], "ON") is False
    assert _province_bbox_intersects([_BC_RING], "BC") is True


def test_province_bbox_intersects_case_insensitive():
    assert _province_bbox_intersects([_ON_RING], "on") is True


def test_province_bbox_intersects_fails_open_on_empty_geometry():
    assert _province_bbox_intersects([], "ON") is True


def test_province_bbox_intersects_fails_open_on_unknown_province():
    assert _province_bbox_intersects([_BC_RING], "ZZ") is True


@pytest.mark.asyncio
async def test_eccc_province_fails_closed_on_cap_fetch_failure():
    """Province mode drops entries whose CAP body can't be fetched (no SGC to verify)."""
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
        # Every CAP body 404s → no SGC code available for any entry.
        "https://cap.naad-adna.pelmorex.com/alerts/en_new_1.cap": (404, ""),
        "https://cap.naad-adna.pelmorex.com/alerts/fr_new_1.cap": (404, ""),
        "https://cap.naad-adna.pelmorex.com/alerts/en_update_1.cap": (404, ""),
        "https://cap.naad-adna.pelmorex.com/alerts/fr_update_1.cap": (404, ""),
        "https://cap.naad-adna.pelmorex.com/alerts/bc_wind_1.cap": (404, ""),
    }
    session = StubSession(responses)
    provider = ECCCProvider()
    alerts = await provider.async_fetch(
        session, {"province": "ON"}, {"language": "en-CA", "feed_source": "alertready"}
    )
    assert alerts == []


@pytest.mark.asyncio
async def test_eccc_provider_returns_empty_when_no_location_configured():
    """Neither province nor GPS → empty list."""
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
    }
    session = StubSession(responses)
    provider = ECCCProvider()
    alerts = await provider.async_fetch(
        session, {}, {"language": "en-CA", "feed_source": "alertready"}
    )
    assert alerts == []


# ---------------------------------------------------------------------------
# CAPContentCache tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cache_serves_cached_url():
    fetch_count = 0

    class CountSession:
        def get(self, url: str, **kw: Any) -> Any:
            class Resp:
                status = 200
                headers: ClassVar[dict[str, str]] = {}

                async def text(self) -> str:
                    nonlocal fetch_count
                    fetch_count += 1
                    return "body"

                async def __aenter__(self) -> Self:
                    return self

                async def __aexit__(self, *a: object) -> None:
                    pass

            return Resp()

    cache = CAPContentCache()
    session = CountSession()
    url = "http://test.example/cap.xml"

    r1 = await cache.get_or_fetch(session, url)
    r2 = await cache.get_or_fetch(session, url)

    assert r1 == "body"
    assert r2 == "body"
    assert fetch_count == 1


@pytest.mark.asyncio
async def test_cache_evicts_when_over_capacity():
    # Budget sized to exactly two bodies: eviction is by bytes, not entries,
    # because CAP body size spans two orders of magnitude across sources.
    cache = CAPContentCache(max_bytes=2 * sys.getsizeof("url1"))

    class FixedSession:
        def get(self, url: str, **kw: Any) -> Any:
            body = url.split("/")[-1]  # Use last path segment as body

            class Resp:
                status = 200
                headers: ClassVar[dict[str, str]] = {}

                async def text(self) -> str:
                    return body

                async def __aenter__(self) -> Self:
                    return self

                async def __aexit__(self, *a: object) -> None:
                    pass

            return Resp()

    session = FixedSession()
    await cache.get_or_fetch(session, "http://test/url1")
    await cache.get_or_fetch(session, "http://test/url2")
    await cache.get_or_fetch(session, "http://test/url3")

    assert "http://test/url1" not in cache._cache
    assert "http://test/url2" in cache._cache
    assert "http://test/url3" in cache._cache


@pytest.mark.asyncio
async def test_cache_returns_none_on_http_error():
    session = StubSession({"http://test/cap.xml": (503, "")})
    cache = CAPContentCache()
    result = await cache.get_or_fetch(session, "http://test/cap.xml")
    assert result is None


def _cache_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        r.getMessage()
        for r in caplog.records
        if r.name == _cap_cache_mod.__name__ and r.levelno == logging.WARNING
    ]


@pytest.mark.asyncio
async def test_cache_warns_once_per_failing_url(caplog):
    # A failed body is never stored, so every poll retries it; PAGASA's own
    # feed links ten bodies on a raw IP whose certificate never matches, and
    # before #303 each one warned on every poll. One warning per URL, the
    # rest at debug, whether the failure is a status or a connection error.
    session = StubSession(
        {
            "http://test/down.cap": (503, ""),
            "http://test/tls.cap": lambda: aiohttp.ClientConnectionError("cert"),
        }
    )
    cache = CAPContentCache()
    with caplog.at_level(logging.DEBUG, logger=_cap_cache_mod.__name__):
        for _ in range(3):
            assert await cache.get_or_fetch(session, "http://test/down.cap") is None
            assert await cache.get_or_fetch(session, "http://test/tls.cap") is None
    warnings = _cache_warnings(caplog)
    assert len(warnings) == 2
    assert any("HTTP 503" in w and "down.cap" in w for w in warnings)
    assert any("cert" in w and "tls.cap" in w for w in warnings)
    debugs = [
        r
        for r in caplog.records
        if r.levelno == logging.DEBUG and "CAP fetch" in r.getMessage()
    ]
    assert len(debugs) == 4


@pytest.mark.asyncio
async def test_cache_warns_again_after_a_url_recovers(caplog):
    # A success clears the mark, so a URL that comes back and then fails
    # again is a new streak and warns again. The budget is too small to
    # store the body, which is what lets the third fetch reach the host.
    session = StubSession(
        {
            "http://test/flaky.cap": [
                lambda: aiohttp.ClientConnectionError("down"),
                "body",
                lambda: aiohttp.ClientConnectionError("down again"),
            ]
        }
    )
    cache = CAPContentCache(max_bytes=1)
    with caplog.at_level(logging.WARNING, logger=_cap_cache_mod.__name__):
        assert await cache.get_or_fetch(session, "http://test/flaky.cap") is None
        assert await cache.get_or_fetch(session, "http://test/flaky.cap") == "body"
        assert await cache.get_or_fetch(session, "http://test/flaky.cap") is None
    assert len(_cache_warnings(caplog)) == 2


@pytest.mark.asyncio
async def test_cache_warned_set_is_bounded(caplog):
    # A feed that rotates failing URLs must not grow the set without limit.
    limit = _cap_cache_mod._MAX_WARNED_URLS
    urls = [f"http://test/{i}.cap" for i in range(limit + 10)]
    session = StubSession({url: (503, "") for url in urls})
    cache = CAPContentCache()
    with caplog.at_level(logging.WARNING, logger=_cap_cache_mod.__name__):
        for url in urls:
            await cache.get_or_fetch(session, url)
    assert len(_cache_warnings(caplog)) == len(urls)
    assert len(cache._warned) == limit
    assert urls[0] not in cache._warned
    assert urls[-1] in cache._warned


@pytest.mark.asyncio
async def test_cache_refuses_a_redirect_when_asked_not_to_follow():
    """``follow_redirects=False`` raises ``Redirected`` naming the Location,
    asks aiohttp not to follow, and caches nothing (#295)."""
    url = "http://test/warnings/mow.X-000.json"
    archive = "http://test/archive/alerts/mow.X-000?contentType=json"
    session = StubSession({url: (302, "", {"Location": archive})})
    cache = CAPContentCache()
    with pytest.raises(_cap_cache_mod.Redirected) as excinfo:
        await cache.get_or_fetch(session, url, follow_redirects=False)
    assert excinfo.value.url == url
    assert excinfo.value.location == archive
    assert session.request_allow_redirects == [False]
    assert len(cache) == 0
    assert cache._inflight == {}
    # A redirect that names nowhere is still a redirect.
    session = StubSession({url: (301, "")})
    with pytest.raises(_cap_cache_mod.Redirected, match="no Location"):
        await cache.get_or_fetch(session, url, follow_redirects=False)


@pytest.mark.asyncio
async def test_cache_default_leaves_following_to_aiohttp():
    session = StubSession({"http://test/cap.xml": "body"})
    cache = CAPContentCache()
    assert await cache.get_or_fetch(session, "http://test/cap.xml") == "body"
    assert session.request_allow_redirects == [True]


@pytest.mark.asyncio
async def test_cache_coalesced_waiter_sees_the_redirect_too():
    url = "http://test/warnings/mow.X-000.json"
    gate: asyncio.Future[None] = asyncio.get_running_loop().create_future()

    class GatedSession:
        def get(self, url: str, **kw: Any) -> Any:
            class Resp:
                status = 302
                headers: ClassVar[dict[str, str]] = {
                    "Location": "http://test/archive/alerts/mow.X-000"
                }

                async def __aenter__(self) -> Self:
                    await gate
                    return self

                async def __aexit__(self, *a: object) -> None:
                    pass

            return Resp()

    cache = CAPContentCache()
    first = asyncio.create_task(
        cache.get_or_fetch(GatedSession(), url, follow_redirects=False)
    )
    await asyncio.sleep(0)
    second = asyncio.create_task(
        cache.get_or_fetch(GatedSession(), url, follow_redirects=False)
    )
    await asyncio.sleep(0)
    gate.set_result(None)
    results = await asyncio.gather(first, second, return_exceptions=True)
    assert all(isinstance(r, _cap_cache_mod.Redirected) for r in results)
    assert cache._inflight == {}


_LATIN1 = b'<?xml version="1.0" encoding="ISO-8859-1"?><alert>Montr\xe9al</alert>'


@pytest.mark.asyncio
async def test_cache_treats_an_undecodable_body_as_a_failed_fetch(caplog):
    """One body in an encoding resp.text() cannot decode costs that alert, not
    the poll: before #371 the UnicodeDecodeError escaped get_or_fetch."""
    url = "http://test/latin1.cap"
    cache = CAPContentCache()
    with caplog.at_level(logging.WARNING):
        assert await cache.get_or_fetch(StubSession({url: (200, _LATIN1)}), url) is None
    assert f"CAP fetch failed for {url}" in caplog.text
    assert len(cache) == 0


@pytest.mark.asyncio
async def test_cache_revalidation_serves_the_cached_body_on_an_undecodable_one():
    url = "http://test/doc.json"
    session = StubSession({url: [(200, "live", {"ETag": '"1"'}), (200, _LATIN1)]})
    cache = CAPContentCache()
    await cache.get_or_fetch(session, url, revalidate=True)
    assert await cache.get_or_fetch(session, url, revalidate=True) == "live"


@pytest.mark.asyncio
async def test_cache_returns_none_on_timeout():
    import aiohttp

    session = StubSession({"http://test/cap.xml": lambda: aiohttp.ServerTimeoutError()})
    cache = CAPContentCache()
    result = await cache.get_or_fetch(session, "http://test/cap.xml")
    assert result is None


@pytest.mark.asyncio
async def test_cache_fetch_timeout_defaults_and_overrides():
    """A caller that names no timeout gets the CAP-body default; one that
    does gets exactly that, and a cache hit asks the session nothing (#196)."""
    session = StubSession({"http://test/a.xml": "a", "http://test/b.xml": "b"})
    cache = CAPContentCache()
    await cache.get_or_fetch(session, "http://test/a.xml")
    await cache.get_or_fetch(session, "http://test/b.xml", timeout=25)
    await cache.get_or_fetch(session, "http://test/b.xml", timeout=99)
    assert [t.total for t in session.request_timeouts] == [
        _cap_cache_mod.DEFAULT_FETCH_TIMEOUT,
        25,
    ]
    assert _cap_cache_mod.DEFAULT_FETCH_TIMEOUT == 10


@pytest.mark.asyncio
async def test_cache_coalesces_concurrent_requests_for_same_url():
    """Two concurrent get_or_fetch calls for the same URL trigger one HTTP GET."""
    fetch_count = 0
    release = asyncio.Event()

    class SlowSession:
        def get(self, url: str, **kw: Any) -> Any:
            class SlowResp:
                status = 200
                headers: ClassVar[dict[str, str]] = {}

                async def text(self) -> str:
                    nonlocal fetch_count
                    fetch_count += 1
                    await release.wait()
                    return "slow-body"

                async def __aenter__(self) -> Self:
                    return self

                async def __aexit__(self, *a: object) -> None:
                    pass

            return SlowResp()

    cache = CAPContentCache()
    session = SlowSession()
    url = "http://test.example/slow.cap"

    task1 = asyncio.create_task(cache.get_or_fetch(session, url))
    await asyncio.sleep(0)  # Let task1 run to its blocking point
    task2 = asyncio.create_task(cache.get_or_fetch(session, url))
    await asyncio.sleep(0)  # Let task2 run (should see inflight)

    release.set()
    r1, r2 = await asyncio.gather(task1, task2)

    assert r1 == "slow-body"
    assert r2 == "slow-body"
    assert fetch_count == 1


class _GatedSession:
    """Holds every response until ``gate`` resolves, so callers can pile up
    on one in-flight fetch."""

    def __init__(self, status: int, headers: dict[str, str] | None = None) -> None:
        self.gate: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.status = status
        self.headers = headers or {}
        self.calls = 0

    def get(self, url: str, **kw: Any) -> Any:
        self.calls += 1
        session = self

        class Resp:
            status = session.status
            headers = session.headers

            async def __aenter__(self) -> Self:
                await session.gate
                return self

            async def __aexit__(self, *a: object) -> None:
                pass

            async def text(self) -> str:
                return "body"

        return Resp()


async def _pile_up(
    cache: CAPContentCache, session: _GatedSession, waiters: int, **kw: Any
) -> list[asyncio.Task[str | None]]:
    """The owner of one fetch plus ``waiters`` coalesced callers, all parked."""
    url = "http://test/shared.json"
    tasks = [asyncio.create_task(cache.get_or_fetch(session, url, **kw))]  # type: ignore[arg-type]
    await asyncio.sleep(0)
    tasks += [
        asyncio.create_task(cache.get_or_fetch(session, url, **kw))  # type: ignore[arg-type]
        for _ in range(waiters)
    ]
    await asyncio.sleep(0)
    return tasks


@pytest.mark.asyncio
async def test_cache_cancelled_waiter_does_not_cancel_siblings():
    """A waiter cancelled by an unload or its own timeout leaves the shared
    fetch running for everyone else; unshielded, the cancellation reached a
    caller that never asked for it and could end the NAAD stream task."""
    cache = CAPContentCache()
    session = _GatedSession(200)
    owner, cancelled, sibling = await _pile_up(cache, session, 2)
    cancelled.cancel()
    await asyncio.sleep(0)
    session.gate.set_result(None)
    results = await asyncio.gather(owner, cancelled, sibling, return_exceptions=True)
    assert results[0] == "body"
    assert isinstance(results[1], asyncio.CancelledError)
    assert results[2] == "body"
    assert session.calls == 1
    assert cache._inflight == {}


@pytest.mark.asyncio
async def test_cache_redirect_after_a_cancelled_waiter_reaches_the_owner():
    """Once a waiter could cancel the shared future, a later redirect made
    the owner's ``set_exception`` raise ``InvalidStateError`` instead."""
    cache = CAPContentCache()
    session = _GatedSession(302, {"Location": "http://test/archive/x"})
    owner, cancelled, sibling = await _pile_up(
        cache, session, 2, follow_redirects=False
    )
    cancelled.cancel()
    await asyncio.sleep(0)
    session.gate.set_result(None)
    results = await asyncio.gather(owner, cancelled, sibling, return_exceptions=True)
    assert isinstance(results[0], _cap_cache_mod.Redirected)
    assert isinstance(results[1], asyncio.CancelledError)
    assert isinstance(results[2], _cap_cache_mod.Redirected)


_REVALIDATED = "http://test/warnings/mow.X-000.json"


async def _cached_then(
    second: Any, first_headers: dict[str, str] | None = None
) -> tuple[CAPContentCache, StubSession, str | None]:
    """Fetch once (200 with validators), then revalidate against ``second``."""
    first = (
        200,
        "live",
        {"ETag": '"7"', "Last-Modified": "Mon, 02 Nov 2026 04:04:34 GMT"}
        if first_headers is None
        else first_headers,
    )
    session = StubSession({_REVALIDATED: [first, second]})
    cache = CAPContentCache()
    kw: dict[str, Any] = {"follow_redirects": False, "revalidate": True}
    assert await cache.get_or_fetch(session, _REVALIDATED, **kw) == "live"
    return cache, session, await cache.get_or_fetch(session, _REVALIDATED, **kw)


@pytest.mark.asyncio
async def test_cache_revalidate_serves_cached_body_on_304():
    cache, session, body = await _cached_then((304, ""))
    assert body == "live"
    assert session.request_headers[0].get("If-None-Match") is None
    assert session.request_headers[1]["If-None-Match"] == '"7"'
    assert session.request_headers[1]["If-Modified-Since"] == (
        "Mon, 02 Nov 2026 04:04:34 GMT"
    )
    assert len(cache) == 1


@pytest.mark.asyncio
async def test_cache_revalidate_replaces_a_changed_body():
    cache, _session, body = await _cached_then((200, "changed", {"ETag": '"8"'}))
    assert body == "changed"
    assert cache._validators[_REVALIDATED] == {"If-None-Match": '"8"'}


@pytest.mark.asyncio
async def test_cache_revalidate_without_validators_sends_a_plain_get():
    """A host that sent no validators is simply asked again."""
    cache, session, body = await _cached_then((200, "again"), first_headers={})
    assert body == "again"
    assert session.request_headers[1] == {}
    assert _REVALIDATED not in cache._validators


@pytest.mark.asyncio
async def test_cache_revalidate_redirect_evicts_and_raises():
    session = StubSession(
        {
            _REVALIDATED: [
                (200, "live", {"ETag": '"7"'}),
                (302, "", {"Location": "http://test/archive/x"}),
            ]
        }
    )
    cache = CAPContentCache()
    kw: dict[str, Any] = {"follow_redirects": False, "revalidate": True}
    await cache.get_or_fetch(session, _REVALIDATED, **kw)
    with pytest.raises(_cap_cache_mod.Redirected):
        await cache.get_or_fetch(session, _REVALIDATED, **kw)
    assert len(cache) == 0
    assert cache.total_bytes == 0
    assert cache._validators == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [404, 410])
async def test_cache_revalidate_gone_evicts(status: int):
    cache, _session, body = await _cached_then((status, ""))
    assert body is None
    assert len(cache) == 0
    assert cache._validators == {}


@pytest.mark.asyncio
async def test_cache_revalidate_failure_serves_cached_body():
    """A 5xx or a dropped request says nothing about the document, and a
    source that ends alerts on absence would otherwise lose a live one."""
    for second in ((503, ""), lambda: aiohttp.ClientConnectionError("reset")):
        cache, _session, body = await _cached_then(second)
        assert body == "live"
        assert len(cache) == 1


@pytest.mark.asyncio
async def test_cache_without_revalidate_sends_nothing_on_hit():
    session = StubSession({_REVALIDATED: (200, "live", {"ETag": '"7"'})})
    cache = CAPContentCache()
    await cache.get_or_fetch(session, _REVALIDATED)
    assert await cache.get_or_fetch(session, _REVALIDATED) == "live"
    assert session.requested == [_REVALIDATED]


@pytest.mark.asyncio
async def test_cache_oversized_replacement_drops_the_old_body():
    """A revalidated body too large to keep must not leave the old one, and
    its validators, standing in for it."""
    session = StubSession(
        {_REVALIDATED: [(200, "x", {"ETag": '"1"'}), (200, "y" * 4096)]}
    )
    cache = CAPContentCache(max_bytes=1024)
    await cache.get_or_fetch(session, _REVALIDATED, revalidate=True)
    assert len(cache) == 1
    assert await cache.get_or_fetch(session, _REVALIDATED, revalidate=True) == (
        "y" * 4096
    )
    assert len(cache) == 0
    assert cache._validators == {}


@pytest.mark.asyncio
async def test_cache_inflight_dict_does_not_grow_unbounded():
    """After N misses all resolve, _inflight is empty."""
    session = StubSession({f"http://test/{i}": f"body{i}" for i in range(10)})
    cache = CAPContentCache()
    urls = [f"http://test/{i}" for i in range(10)]
    await asyncio.gather(*[cache.get_or_fetch(session, u) for u in urls])
    assert len(cache._inflight) == 0


# fetch(): the body, or which kind of miss it was (#530)

_DOC = "http://test/doc.cap"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response", "expected"),
    [
        ("body", ("body", False)),
        ((404, ""), (None, False)),
        ((410, ""), (None, False)),
        ((403, ""), (None, True)),
        ((503, ""), (None, True)),
        ((200, _LATIN1), (None, True)),
        (lambda: aiohttp.ClientConnectionError("refused"), (None, True)),
        (lambda: aiohttp.ServerTimeoutError(), (None, True)),
    ],
    ids=["200", "404", "410", "403", "503", "undecodable", "refused", "timeout"],
)
async def test_fetch_says_which_kind_of_miss(response: Any, expected: tuple):
    """A 404 or 410 is the host's answer about the document. Anything else
    that ends without a body is a failure to read it."""
    fetched = await CAPContentCache().fetch(StubSession({_DOC: response}), _DOC)
    assert fetched == expected


@pytest.mark.asyncio
async def test_fetch_hit_is_not_a_failure():
    session = StubSession({_DOC: ["body", (503, "")]})
    cache = CAPContentCache()
    await cache.fetch(session, _DOC)
    assert await cache.fetch(session, _DOC) == ("body", False)
    assert session.requested == [_DOC]


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "body"), [(503, "live"), (404, None)])
async def test_fetch_revalidation_miss_is_never_a_failure(
    status: int, body: str | None
):
    """A 503 serves the cached body and a 404 is the host's answer."""
    session = StubSession({_DOC: ["live", (status, "")]})
    cache = CAPContentCache()
    await cache.fetch(session, _DOC)
    assert await cache.fetch(session, _DOC, revalidate=True) == (body, False)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "failed"), [(503, True), (404, False)])
async def test_fetch_coalesced_waiter_gets_the_owners_outcome(
    status: int, failed: bool
):
    cache = CAPContentCache()
    session = _GatedSession(status)
    owner = asyncio.create_task(cache.fetch(session, _DOC))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    waiter = asyncio.create_task(cache.fetch(session, _DOC))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    session.gate.set_result(None)
    assert await asyncio.gather(owner, waiter) == [(None, failed)] * 2
    assert session.calls == 1


@pytest.mark.asyncio
async def test_fetch_owner_cancelled_is_a_failure_for_its_waiters():
    """The waiter was told nothing about the document, so it must not read
    the miss as the host saying the document is gone."""
    cache = CAPContentCache()
    session = _GatedSession(200)
    owner = asyncio.create_task(cache.fetch(session, _DOC))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    waiter = asyncio.create_task(cache.fetch(session, _DOC))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    owner.cancel()
    assert await waiter == (None, True)
    assert cache._inflight == {}


# ---------------------------------------------------------------------------
# build_alerts_from_cap_docs — shared doc→alert builder (streaming + backfill)
# ---------------------------------------------------------------------------


def _docs(*names: str) -> list:
    docs = []
    for name in names:
        doc = _parse_cap_alert(_fixture(name))
        assert doc is not None
        docs.append(doc)
    return docs


def test_build_alerts_from_cap_docs_merges_bilingual_pair():
    """en + fr docs sharing a bilingual key merge into one alert (no envelope meta)."""
    docs = _docs("eccc_cap_en_new_1.xml", "eccc_cap_fr_new_1.xml")
    alerts = build_alerts_from_cap_docs(
        docs, province="ON", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
    )
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.language == "en-CA"
    assert alert.language_alt == "fr-CA"
    assert alert.headline_alt != ""
    # Built purely from the CAP body: no Atom id available.
    assert alert.url == ""


def test_build_alerts_from_cap_docs_resolves_revision_chain():
    """An UPDATE referencing a NEW supersedes it; only the leaf survives."""
    docs = _docs(
        "eccc_cap_en_new_1.xml",
        "eccc_cap_fr_new_1.xml",
        "eccc_cap_en_update_1.xml",
        "eccc_cap_fr_update_1.xml",
    )
    alerts = build_alerts_from_cap_docs(
        docs, province="ON", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
    )
    assert len(alerts) == 1
    assert alerts[0].msg_type == "Update"


def test_build_alerts_from_cap_docs_province_sgc_filters_foreign():
    """SGC province check drops a BC doc when ON is configured."""
    docs = _docs("eccc_cap_bc_wind_1.xml")
    assert (
        build_alerts_from_cap_docs(
            docs, province="ON", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
        )
        == []
    )
    # …and keeps it for its own province.
    assert (
        len(
            build_alerts_from_cap_docs(
                docs, province="BC", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
            )
        )
        == 1
    )


def test_build_alerts_from_cap_docs_gps_filters_on_cap_body_polygon():
    """GPS mode filters against the CAP-body polygon (Ottawa ring)."""
    docs = _docs("eccc_cap_en_new_1.xml", "eccc_cap_fr_new_1.xml")
    inside = build_alerts_from_cap_docs(
        docs, province="", gps_lat=45.2, gps_lon=-75.7, preferred_lang="en-CA"
    )
    assert len(inside) == 1
    outside = build_alerts_from_cap_docs(
        docs, province="", gps_lat=10.0, gps_lon=10.0, preferred_lang="en-CA"
    )
    assert outside == []


def test_build_alerts_from_cap_docs_uses_atom_metadata_when_supplied():
    """Backfill/poll path can supply envelope niceties (atom id, web) by identifier."""
    docs = _docs("eccc_cap_en_new_1.xml")
    identifier = docs[0].identifier
    alerts = build_alerts_from_cap_docs(
        docs,
        province="ON",
        gps_lat=None,
        gps_lon=None,
        preferred_lang="en-CA",
        atom_meta_by_id={
            identifier: {"atom_id": "https://atom/id", "language": "en-CA"}
        },
        web_by_id={identifier: "https://fallback.web/"},
    )
    assert len(alerts) == 1
    assert alerts[0].url == "https://atom/id"


@pytest.mark.asyncio
async def test_async_fetch_docs_returns_region_relevant_docs():
    """async_fetch_docs returns parsed CAPDocs; the foreign-province body is never fetched."""
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
        **_cap_responses(),
    }
    session = StubSession(responses)
    provider = ECCCProvider()
    docs = await provider.async_fetch_docs(
        session,
        {"province": "ON"},
        {"language": "en-CA", "feed_source": "alertready"},
        cap_content_cache=CAPContentCache(),
    )
    # ON entries (en/fr × new/update) parse; the BC body is bbox-gated pre-fetch.
    identifiers = {d.identifier for d in docs}
    assert "urn:oid:2.49.0.1.124.test.2026.NEW.EN" in identifiers
    assert (
        "https://cap.naad-adna.pelmorex.com/alerts/bc_wind_1.cap"
        not in session.requested
    )


@pytest.mark.asyncio
async def test_async_fetch_equals_build_over_fetch_docs():
    """async_fetch output matches building alerts from async_fetch_docs (parity)."""
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
        **_cap_responses(),
    }
    provider = ECCCProvider()

    alerts = await provider.async_fetch(
        StubSession(responses),
        {"province": "ON"},
        {"language": "en-CA", "feed_source": "alertready"},
    )
    docs = await provider.async_fetch_docs(
        StubSession(responses),
        {"province": "ON"},
        {"language": "en-CA", "feed_source": "alertready"},
    )
    built = build_alerts_from_cap_docs(
        docs, province="ON", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
    )
    assert {a.id for a in alerts} == {a.id for a in built}
    assert len(alerts) == len(built) == 1


def _doc_with_status(status: str):
    """A minimal ON-province CAP doc carrying the given <status>."""
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">'
        f"<identifier>urn:oid:status-{status}</identifier>"
        "<sender>CWTO</sender><sent>2026-07-22T12:00:00-00:00</sent>"
        f"<status>{status}</status><msgType>Alert</msgType><scope>Public</scope>"
        "<info><language>en-CA</language><category>Met</category>"
        "<event>Wind Warning</event><severity>Moderate</severity>"
        "<headline>Wind Warning in effect</headline>"
        "<area><areaDesc>Ottawa</areaDesc>"
        "<polygon>45.0,-76.0 45.0,-75.5 45.5,-75.5 45.5,-76.0 45.0,-76.0</polygon>"
        "<geocode><valueName>profile:CAP-CP:Location:0.3</valueName>"
        "<value>3506008</value></geocode>"
        "</area></info></alert>"
    )
    doc = _parse_cap_alert(xml)
    assert doc is not None
    return doc


@pytest.mark.parametrize("status", ["Test", "Exercise", "Draft", "System"])
def test_build_alerts_from_cap_docs_drops_non_actual(status: str):
    """The stream carries the whole NAAD channel; only Actual alerts are real."""
    docs = [_doc_with_status(status)]
    assert (
        build_alerts_from_cap_docs(
            docs, province="ON", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
        )
        == []
    )


@pytest.mark.parametrize(
    ("status", "kept"),
    [("Test", True), ("Exercise", True), ("Draft", False), ("System", False)],
)
def test_build_alerts_from_cap_docs_keeps_drills_when_opted_in(status: str, kept: bool):
    """The option admits Test and Exercise only; heartbeats stay out (#438)."""
    alerts = build_alerts_from_cap_docs(
        [_doc_with_status(status)],
        province="ON",
        gps_lat=None,
        gps_lon=None,
        preferred_lang="en-CA",
        include_tests=True,
    )
    assert [a.status for a in alerts] == ([status] if kept else [])


def test_doc_matches_region_admits_a_drill_when_opted_in():
    kwargs = {"gps_lat": None, "gps_lon": None, "preferred_lang": "en-CA"}
    doc = _doc_with_status("Exercise")
    assert doc_matches_region(doc, province="ON", **kwargs) is False
    assert doc_matches_region(doc, province="ON", include_tests=True, **kwargs)


@pytest.mark.parametrize(
    ("status", "include_tests", "survives"),
    [
        ("Actual", False, True),
        ("Test", False, False),
        ("Test", True, True),
        ("Draft", True, False),
        # An entry with no status never got past the envelope, and still doesn't.
        ("", True, False),
    ],
)
def test_envelope_prefilter_screens_status(
    status: str, include_tests: bool, survives: bool
):
    cats = {"geocode": "35", "language": "en-CA"}
    if status:
        cats["status"] = status
    entry = _eccc_mod._FeedEntry(
        cats=cats,
        summary="Area: Ottawa",
        polygons=[],
        cap_url="https://example.invalid/a.cap",
        web_url="",
        atom_id="atom-1",
        title="",
        oid="urn:oid:1",
        polygon=None,
    )
    survivors = _eccc_mod._prefilter_entries(
        [entry], "ON", None, None, include_tests=include_tests
    )
    assert bool(survivors) is survives


def test_build_alerts_from_cap_docs_keeps_actual():
    docs = [_doc_with_status("Actual")]
    assert (
        len(
            build_alerts_from_cap_docs(
                docs, province="ON", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
            )
        )
        == 1
    )


def test_build_alerts_from_cap_docs_fails_open_on_missing_status():
    """<status> is mandatory CAP; a doc without one is malformed, not a test message."""
    doc = _doc_with_status("Actual")
    assert (
        len(
            build_alerts_from_cap_docs(
                [replace(doc, status="")],
                province="ON",
                gps_lat=None,
                gps_lon=None,
                preferred_lang="en-CA",
            )
        )
        == 1
    )


def test_doc_matches_region_province():
    """Streaming admission test: SGC province match."""
    docs = _docs("eccc_cap_bc_wind_1.xml")
    kwargs = {"gps_lat": None, "gps_lon": None, "preferred_lang": "en-CA"}
    assert doc_matches_region(docs[0], province="BC", **kwargs) is True
    assert doc_matches_region(docs[0], province="ON", **kwargs) is False


def test_doc_matches_region_gps_and_status():
    docs = _docs("eccc_cap_en_new_1.xml")
    kwargs = {"province": "", "preferred_lang": "en-CA"}
    assert doc_matches_region(docs[0], gps_lat=45.2, gps_lon=-75.7, **kwargs) is True
    assert doc_matches_region(docs[0], gps_lat=10.0, gps_lon=10.0, **kwargs) is False
    # Non-Actual never enters the live set, whatever its geography.
    assert (
        doc_matches_region(
            _doc_with_status("Test"),
            province="ON",
            gps_lat=None,
            gps_lon=None,
            preferred_lang="en-CA",
        )
        is False
    )


# ---------------------------------------------------------------------------
# Area-group lifecycle — Alert_Location_Status (issue #45)
# ---------------------------------------------------------------------------

# ECCC segments one CAP document into an <info> block per (language × area
# group). The mixed fixture holds four: en/fr "active" over Calgary expiring
# +16 h, en/fr "ended" over Medicine Hat expiring +1 h. Points inside each ring:
_CALGARY = (52.0, -114.06)  # active group
_MEDICINE_HAT = (50.0, -112.06)  # ended group
_OTTAWA = (45.2, -75.7)  # neither


def _mixed_doc():
    (doc,) = _docs("eccc_cap_mixed_area_groups.xml")
    return doc


def test_location_status_prefers_11_over_10():
    """v1.1 wins when both layers are present, matching Alert_Name precedence."""
    info = CAPInfoDoc(
        parameters={
            "layer:EC-MSC-SMC:1.0:Alert_Location_Status": "active",
            "layer:EC-MSC-SMC:1.1:Alert_Location_Status": "ended",
        }
    )
    assert _location_status(info) == "ended"
    # Either layer alone is read…
    assert (
        _location_status(
            CAPInfoDoc(
                parameters={"layer:EC-MSC-SMC:1.0:Alert_Location_Status": "ended"}
            )
        )
        == "ended"
    )
    # …and a block with neither carries no signal.
    assert _location_status(CAPInfoDoc()) == ""


def test_is_terminal_info_fails_open_on_unknown_status():
    """Only the two known terminal tokens end an area group; anything else is live.

    11 of 92 documents in the 2026-07-22 national sample came from non-ECCC
    senders (Amber, flood, 911) with no such parameter at all — reading absence
    as terminal would silently drop them.
    """
    for status in ("", "active", "some_future_token"):
        info = CAPInfoDoc(
            parameters={"layer:EC-MSC-SMC:1.1:Alert_Location_Status": status}
            if status
            else {}
        )
        assert _is_terminal_info(info) is False, status
    for status in ("ended", "cancelled", "transitioned_out"):
        info = CAPInfoDoc(
            parameters={"layer:EC-MSC-SMC:1.1:Alert_Location_Status": status}
        )
        assert _is_terminal_info(info) is True, status


def test_select_region_info_gps_picks_users_area_group():
    """A GPS user inside the ended group gets *that* block, not infos[0].

    Core defect A: language-only selection always returned the first matching
    block, which is empirically the active one, so the entity read another area
    group's expires, severity and headline.
    """
    doc = _mixed_doc()
    lat, lon = _MEDICINE_HAT
    info = _select_region_info(
        doc, language="en-CA", province="", gps_lat=lat, gps_lon=lon
    )
    assert info is not None
    assert info is not doc.infos[0]
    assert info.headline == "yellow warning - air quality - ended"
    assert _is_terminal_info(info) is True


def test_select_region_info_prefers_active_when_both_match():
    """Province mode sees both groups; the alert is still live somewhere in AB."""
    doc = _mixed_doc()
    info = _select_region_info(
        doc, language="en-CA", province="AB", gps_lat=None, gps_lon=None
    )
    assert info is not None
    assert info.headline == "yellow warning - air quality - in effect"
    assert _is_terminal_info(info) is False


def test_select_region_info_returns_none_when_no_block_matches():
    """Out-of-region: the document does not concern this configuration."""
    doc = _mixed_doc()
    lat, lon = _OTTAWA
    assert (
        _select_region_info(
            doc, language="en-CA", province="", gps_lat=lat, gps_lon=lon
        )
        is None
    )
    assert (
        _select_region_info(
            doc, language="en-CA", province="ON", gps_lat=None, gps_lon=None
        )
        is None
    )


def test_select_region_info_single_info_unchanged():
    """One-area-group documents behave exactly as _select_info did."""
    (doc,) = _docs("eccc_cap_en_new_1.xml")
    only = doc.infos[0]
    assert (
        _select_region_info(
            doc, language="en-CA", province="ON", gps_lat=None, gps_lon=None
        )
        is only
    )
    # Unmatched language still falls back to the block that exists.
    assert (
        _select_region_info(
            doc, language="de-DE", province="ON", gps_lat=None, gps_lon=None
        )
        is only
    )


def test_all_ended_document_is_terminal():
    """Every block ended → a terminal alert, not a live "…- ended" entity.

    Core defect B: msgType stays Update and expires is an hour out, so the old
    code published an active entity whose headline read "ended".
    """
    from custom_components.cap_alerts.normalize import normalize_alerts

    docs = _docs("eccc_cap_all_ended.xml")
    alerts = build_alerts_from_cap_docs(
        docs, province="AB", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
    )
    assert len(alerts) == 1
    assert alerts[0].lifecycle_status == "ended"
    (normalized,) = normalize_alerts(alerts)
    # "cancel" because expires is still an hour out: this alert was ended
    # early rather than run to completion (issue #95).
    assert normalized.phase == "cancel"


def test_mixed_area_groups_province_prefers_active():
    """False-all-clear guard: a mixed document must stay live in province mode.

    The province has no finer location than its SGC prefix, so "still in effect
    somewhere in AB" is the honest reading. Announcing an all-clear to users in
    the still-active part is the worst failure mode here.
    """
    from custom_components.cap_alerts.normalize import normalize_alerts

    alerts = build_alerts_from_cap_docs(
        [_mixed_doc()],
        province="AB",
        gps_lat=None,
        gps_lon=None,
        preferred_lang="en-CA",
    )
    assert len(alerts) == 1
    assert "in effect" in alerts[0].headline
    assert alerts[0].lifecycle_status == "active"
    (normalized,) = normalize_alerts(alerts)
    assert normalized.phase not in ("cancel", "expired")


def test_gps_inside_ended_group_yields_a_terminal_alert():
    """The #45 report, end to end: a user in the ended sub-area is released."""
    from custom_components.cap_alerts.normalize import normalize_alerts

    lat, lon = _MEDICINE_HAT
    alerts = build_alerts_from_cap_docs(
        [_mixed_doc()],
        province="",
        gps_lat=lat,
        gps_lon=lon,
        preferred_lang="en-CA",
    )
    assert len(alerts) == 1
    assert alerts[0].lifecycle_status == "ended"
    (normalized,) = normalize_alerts(alerts)
    # Ended early, so "cancel" rather than "expired" (issue #95).
    assert normalized.phase == "cancel"


def test_build_alerts_deduplicates_repeated_documents():
    """One Atom entry per (language × area group), all linking one CAP body.

    Defect C: the GeoRSS path hands the same document over up to four times.
    Left in, every copy resolved to the same <info> and the merge spliced the
    alert with itself — same language in headline and headline_alt.
    """
    doc = _mixed_doc()
    kwargs: dict[str, Any] = {
        "province": "AB",
        "gps_lat": None,
        "gps_lon": None,
        "preferred_lang": "en-CA",
    }
    once = build_alerts_from_cap_docs([doc], **kwargs)
    four_times = build_alerts_from_cap_docs([doc] * 4, **kwargs)

    assert len(four_times) == len(once) == 1
    assert four_times[0] == once[0]
    # Genuinely bilingual, not the same language spliced into both slots.
    assert four_times[0].language == "en-CA"
    assert four_times[0].language_alt == "fr-CA"
    assert "en vigueur" in four_times[0].headline_alt


def test_build_alerts_bilingual_primary_is_preferred_language():
    """The user's language wins, and the alternate carries the *other* one."""
    alerts = build_alerts_from_cap_docs(
        [_mixed_doc()],
        province="AB",
        gps_lat=None,
        gps_lon=None,
        preferred_lang="fr-CA",
    )
    assert len(alerts) == 1
    alert = alerts[0]
    assert alert.language == "fr-CA"
    assert alert.language_alt == "en-CA"
    assert "en vigueur" in alert.headline
    assert alert.headline_alt != alert.headline
    assert "in effect" in alert.headline_alt


@pytest.mark.parametrize("entry_language", ["en-CA", "fr-CA"])
def test_build_alerts_bilingual_ignores_atom_entry_language(entry_language: str):
    """Which entry landed last in the feed must not decide the primary language.

    ``atom_meta_by_id`` is keyed by identifier and is last-write-wins across an
    entry group, so the surviving language is an artefact of feed order. The CAP
    body carries both languages; ``preferred_lang`` is honoured against it.
    """
    doc = _mixed_doc()
    alerts = build_alerts_from_cap_docs(
        [doc],
        province="AB",
        gps_lat=None,
        gps_lon=None,
        preferred_lang="fr-CA",
        atom_meta_by_id={doc.identifier: {"language": entry_language}},
    )
    assert len(alerts) == 1
    assert alerts[0].language == "fr-CA"
    assert alerts[0].language_alt == "en-CA"


def test_doc_matches_region_matches_terminal_only_block():
    """Streaming-path guard: admission must keep the doc that ends the alert.

    The active group is out of region and only the ended group covers the user.
    Rejecting it here would mean the coordinator never learns the alert ended
    and the entity lingers — issue #45 on the streaming path.
    """
    lat, lon = _MEDICINE_HAT
    assert (
        doc_matches_region(
            _mixed_doc(),
            province="",
            gps_lat=lat,
            gps_lon=lon,
            preferred_lang="en-CA",
        )
        is True
    )


# ---------------------------------------------------------------------------
# Multi-host feed union (issue #38)
# ---------------------------------------------------------------------------

# An Ontario polygon shared by the union fixtures: envelope georss text is
# whitespace-separated "lat lon lat lon …"; the CAP-body form is comma-paired.
_UNION_ON_GEORSS = "45.0 -76.0 45.0 -75.5 45.5 -75.5 45.5 -76.0 45.0 -76.0"
_UNION_ON_CAP_POLY = "45.0,-76.0 45.0,-75.5 45.5,-75.5 45.5,-76.0 45.0,-76.0"


def _atom_feed(authority: str, entries: list[dict[str, str]]) -> str:
    """Build a NAAD-shaped Atom feed with live-shaped ``tag:<authority>`` ids.

    Each entry dict carries: ``oid`` (embedded in the Atom ``<id>`` as
    ``…/urn:oid:X``), ``cap_href``, ``polygon`` (georss text), and optional
    ``lang`` / ``status`` / ``title`` / ``web``.
    """
    parts = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            '<feed xmlns="http://www.w3.org/2005/Atom" '
            'xmlns:georss="http://www.georss.org/georss">'
        ),
        f"<id>tag:{authority},2026:feed.atom</id>",
    ]
    for e in entries:
        lang = e.get("lang", "en-CA")
        web = e.get("web", "https://www.weather.gc.ca/warnings/alert_en.html")
        parts += [
            "<entry>",
            f"<id>tag:{authority},2026:feed.atom/{e['oid']}</id>",
            f"<title>{e.get('title', 'Wind Warning in effect')}</title>",
            f'<link rel="alternate" type="application/cap+xml" href="{e["cap_href"]}"/>',
            f'<link rel="alternate" type="text/html" href="{web}"/>',
            f'<category term="status={e.get("status", "Actual")}"/>',
            '<category term="msgType=Alert"/>',
            f'<category term="language={lang}"/>',
            f"<georss:polygon>{e['polygon']}</georss:polygon>",
            "</entry>",
        ]
    parts.append("</feed>")
    return "".join(parts)


def _union_cap(
    identifier: str,
    *,
    sgc: str = "3506008",
    polygon: str = _UNION_ON_CAP_POLY,
    lang: str = "en-CA",
    event: str = "Wind Warning",
    event_code: str = "wind",
    headline: str = "Wind Warning in effect",
) -> str:
    """A minimal single-info Ontario CAP body for the union tests.

    ``event_code`` feeds the CAP-CP eventCode that ``_bilingual_key`` hashes, so
    distinct values yield distinct alert identities (same sender/sent/polygon
    would otherwise collapse into one).
    """
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">'
        f"<identifier>{identifier}</identifier>"
        "<sender>CWTO</sender><sent>2099-07-22T12:00:00-00:00</sent>"
        "<status>Actual</status><msgType>Alert</msgType><scope>Public</scope>"
        f"<info><language>{lang}</language><category>Met</category>"
        f"<event>{event}</event><severity>Moderate</severity>"
        f"<headline>{headline}</headline>"
        "<eventCode><valueName>profile:CAP-CP:Event:0.4</valueName>"
        f"<value>{event_code}</value></eventCode>"
        "<area><areaDesc>Somewhere</areaDesc>"
        f"<polygon>{polygon}</polygon>"
        "<geocode><valueName>profile:CAP-CP:Location:0.3</valueName>"
        f"<value>{sgc}</value></geocode>"
        "</area></info></alert>"
    )


def _atom_id_entry(atom_id: str) -> Element:
    entry = Element(f"{{{NS_ATOM}}}entry")
    SubElement(entry, f"{{{NS_ATOM}}}id").text = atom_id
    return entry


def test_resolve_feed_urls_auto_returns_both_in_order():
    both = [
        ("alertready", _eccc_mod.NAAD_FEED_ALERTREADY),
        ("pelmorex", _eccc_mod.NAAD_FEED_PELMOREX),
    ]
    assert _resolve_feed_urls({}) == both  # absent option → auto
    assert _resolve_feed_urls({"feed_source": "auto"}) == both


def test_resolve_feed_urls_named_source():
    assert _resolve_feed_urls({"feed_source": "pelmorex"}) == [
        ("pelmorex", _eccc_mod.NAAD_FEED_PELMOREX)
    ]
    assert _resolve_feed_urls({"feed_source": "alertready"}) == [
        ("alertready", _eccc_mod.NAAD_FEED_ALERTREADY)
    ]


def test_resolve_feed_urls_unrecognised_fails_open_to_both():
    assert _resolve_feed_urls({"feed_source": "garbage"}) == _resolve_feed_urls({})


def test_entry_oid_extracts_oid_across_hosts():
    oid = "urn:oid:2.49.0.1.124.abc.2026"
    ar = _atom_id_entry(f"tag:rsstrainingdqs.alertready.ca,2026:feed.atom/{oid}")
    pel = _atom_id_entry(f"tag:rss.naad-adna.pelmorex.com,2026:feed.atom/{oid}")
    assert _entry_oid(ar) == oid
    assert _entry_oid(ar) == _entry_oid(pel)


def test_entry_oid_fails_open_to_whole_id_without_oid():
    # The synthetic eccc_naad_atom.xml fixture carries no OID in its ids.
    atom_id = "https://www.naad-adna.pelmorex.com/uuid-en-new-1"
    assert _entry_oid(_atom_id_entry(atom_id)) == atom_id


@pytest.mark.asyncio
async def test_union_merges_hosts_deduplicated_by_oid():
    """auto unions both hosts; a shared OID is fetched once, from alertready."""
    shared, ar_only, pel_only = (
        "urn:oid:2.49.0.1.124.test.2026.SHARED",
        "urn:oid:2.49.0.1.124.test.2026.AR",
        "urn:oid:2.49.0.1.124.test.2026.PEL",
    )
    ar_shared = "https://cap.alertready.ca/shared.cap"
    pel_shared = "http://capcp2.naad-adna.pelmorex.com/shared.cap"
    ar_href = "https://cap.alertready.ca/ar_only.cap"
    pel_href = "http://capcp2.naad-adna.pelmorex.com/pel_only.cap"

    responses: dict[str, Any] = {
        _eccc_mod.NAAD_FEED_ALERTREADY: _atom_feed(
            "rsstrainingdqs.alertready.ca",
            [
                {"oid": shared, "cap_href": ar_shared, "polygon": _UNION_ON_GEORSS},
                {"oid": ar_only, "cap_href": ar_href, "polygon": _UNION_ON_GEORSS},
            ],
        ),
        _eccc_mod.NAAD_FEED_PELMOREX: _atom_feed(
            "rss.naad-adna.pelmorex.com",
            [
                {"oid": shared, "cap_href": pel_shared, "polygon": _UNION_ON_GEORSS},
                {"oid": pel_only, "cap_href": pel_href, "polygon": _UNION_ON_GEORSS},
            ],
        ),
        ar_shared: _union_cap("urn:oid:cap.SHARED", event_code="shared"),
        pel_shared: _union_cap("urn:oid:cap.SHARED", event_code="shared"),
        ar_href: _union_cap("urn:oid:cap.AR", event_code="aronly"),
        pel_href: _union_cap("urn:oid:cap.PEL", event_code="pelonly"),
    }
    session = StubSession(responses)
    alerts = await ECCCProvider().async_fetch(
        session, {"province": "ON"}, {"language": "en-CA"}
    )
    # shared + alertready-only + pelmorex-only = three distinct alerts.
    assert len(alerts) == 3
    # Decision 4: alertready's href wins the shared alert; the pelmorex (cleartext
    # HTTP) href for the same alert is never fetched (risk 2).
    assert ar_shared in session.requested
    assert pel_shared not in session.requested
    # Union still reaches the pelmorex-only alert.
    assert pel_href in session.requested


@pytest.mark.asyncio
async def test_union_tolerates_one_host_failing_and_warns_once(caplog):
    """One host down → alerts still come from the other, one warning per streak."""
    pel_href = "http://capcp2.naad-adna.pelmorex.com/pel.cap"
    pelmorex_feed = _atom_feed(
        "rss.naad-adna.pelmorex.com",
        [
            {
                "oid": "urn:oid:test.PEL",
                "cap_href": pel_href,
                "polygon": _UNION_ON_GEORSS,
            }
        ],
    )
    responses: dict[str, Any] = {
        _eccc_mod.NAAD_FEED_ALERTREADY: (503, ""),
        _eccc_mod.NAAD_FEED_PELMOREX: pelmorex_feed,
        pel_href: _union_cap("urn:oid:cap.PEL"),
    }
    provider = ECCCProvider()

    with caplog.at_level(logging.WARNING):
        alerts = await provider.async_fetch(
            StubSession(responses), {"province": "ON"}, {"language": "en-CA"}
        )
    assert len(alerts) == 1  # served by pelmorex despite alertready 503

    def _alertready_warnings() -> list:
        return [
            r
            for r in caplog.records
            if r.levelno == logging.WARNING and "alertready" in r.getMessage()
        ]

    assert len(_alertready_warnings()) == 1

    # A second consecutive failure logs nothing further.
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await provider.async_fetch(
            StubSession(responses), {"province": "ON"}, {"language": "en-CA"}
        )
    assert _alertready_warnings() == []

    # A success re-arms the warning for the next failure streak.
    ok = dict(responses)
    ok[_eccc_mod.NAAD_FEED_ALERTREADY] = _atom_feed("rsstrainingdqs.alertready.ca", [])
    await provider.async_fetch(
        StubSession(ok), {"province": "ON"}, {"language": "en-CA"}
    )
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await provider.async_fetch(
            StubSession(responses), {"province": "ON"}, {"language": "en-CA"}
        )
    assert len(_alertready_warnings()) == 1


@pytest.mark.asyncio
async def test_union_all_hosts_failing_raises_naming_both():
    responses: dict[str, Any] = {
        _eccc_mod.NAAD_FEED_ALERTREADY: (503, ""),
        _eccc_mod.NAAD_FEED_PELMOREX: (500, ""),
    }
    with pytest.raises(_eccc_mod.ProviderError) as excinfo:
        await ECCCProvider().async_fetch(
            StubSession(responses), {"province": "ON"}, {"language": "en-CA"}
        )
    message = str(excinfo.value)
    assert "alertready" in message and "pelmorex" in message


@pytest.mark.asyncio
async def test_feed_source_override_fetches_only_pelmorex():
    pel_href = "http://capcp2.naad-adna.pelmorex.com/pel.cap"
    responses: dict[str, Any] = {
        _eccc_mod.NAAD_FEED_ALERTREADY: _atom_feed("rsstrainingdqs.alertready.ca", []),
        _eccc_mod.NAAD_FEED_PELMOREX: _atom_feed(
            "rss.naad-adna.pelmorex.com",
            [
                {
                    "oid": "urn:oid:test.P",
                    "cap_href": pel_href,
                    "polygon": _UNION_ON_GEORSS,
                }
            ],
        ),
        pel_href: _union_cap("urn:oid:cap.P"),
    }
    session = StubSession(responses)
    alerts = await ECCCProvider().async_fetch(
        session,
        {"province": "ON"},
        {"language": "en-CA", "feed_source": "pelmorex"},
    )
    assert len(alerts) == 1
    assert _eccc_mod.NAAD_FEED_ALERTREADY not in session.requested
    assert _eccc_mod.NAAD_FEED_PELMOREX in session.requested


@pytest.mark.asyncio
async def test_feed_source_alertready_parity_with_single_host_fixture():
    """feed_source=alertready reproduces the pre-union single-host result exactly."""
    responses: dict[str, Any] = {
        "https://rss.alertready.ca/": _atom_xml(),
        **_cap_responses(),
    }
    session = StubSession(responses)
    alerts = await ECCCProvider().async_fetch(
        session,
        {"province": "ON"},
        {"language": "en-CA", "feed_source": "alertready"},
    )
    assert len(alerts) == 1
    assert alerts[0].event == "Freezing Drizzle Advisory"
    # Pinned to one host: pelmorex is never contacted.
    assert _eccc_mod.NAAD_FEED_PELMOREX not in session.requested


@pytest.mark.asyncio
async def test_union_dedup_runs_after_region_filter():
    """Decision 3: dedup on survivors, not raw entries.

    A document with four entries (en/fr × active/ended) carries a *different*
    polygon per area group. The user's GPS sits in the ended group only, and the
    active entries sort first. Deduplicating raw entries by OID would keep the
    first (active) entry, whose polygon excludes the user, and drop the whole
    document — even though the user's own (ended) area group matched. Fails
    against a build that deduplicates before the region filter.
    """
    calgary = "51.8 -114.2 52.2 -114.2 52.0 -113.8 51.8 -114.2"  # active group
    med_hat = "49.8 -112.2 50.2 -112.2 50.0 -111.8 49.8 -112.2"  # ended group
    cap_href = "https://cap.alertready.ca/mixed.cap"
    oid = "urn:oid:2.49.0.1.124.test.2026.MIXED"
    feed = _atom_feed(
        "rsstrainingdqs.alertready.ca",
        [
            {"oid": oid, "cap_href": cap_href, "polygon": calgary, "lang": "en-CA"},
            {"oid": oid, "cap_href": cap_href, "polygon": calgary, "lang": "fr-CA"},
            {"oid": oid, "cap_href": cap_href, "polygon": med_hat, "lang": "en-CA"},
            {"oid": oid, "cap_href": cap_href, "polygon": med_hat, "lang": "fr-CA"},
        ],
    )
    responses: dict[str, Any] = {
        _eccc_mod.NAAD_FEED_ALERTREADY: feed,
        cap_href: _fixture("eccc_cap_mixed_area_groups.xml"),
    }
    lat, lon = _MEDICINE_HAT
    alerts = await ECCCProvider().async_fetch(
        StubSession(responses),
        {"gps_loc": f"{lat},{lon}"},
        {"language": "en-CA", "feed_source": "alertready"},
    )
    assert len(alerts) == 1
    assert alerts[0].lifecycle_status == "ended"


# ---------------------------------------------------------------------------
# NAAD short-term repository (issue #164)
# ---------------------------------------------------------------------------

repository_url = _eccc_mod.repository_url
repository_url_candidates = _eccc_mod.repository_url_candidates


def test_repository_url_folds_sent_and_identifier():
    """The naming convention, pinned to a live sample.

    Probe of 2026-08-22: the GeoRSS index link for this alert and the URL built
    from its CAP ``sent`` and ``identifier`` were the same string, and the
    heartbeat reference for it fetched 200. GUID identifiers (Pelmorex test
    messages, provincial EMOs) fold their hyphens the same way.
    """
    assert repository_url(
        "2026-08-22T00:07:04-00:00", "urn:oid:2.49.0.1.124.2909968759.2026"
    ) == (
        "https://cap.alertready.ca/2026-08-22/"
        "2026_08_22T00_07_04_00_00Iurn_oid_2.49.0.1.124.2909968759.2026.xml"
    )
    assert repository_url(
        "2026-08-21T06:53:59-04:00", "6143CFCD-8B2A-40B0-A026-1271CA858521"
    ) == (
        "https://cap.alertready.ca/2026-08-21/"
        "2026_08_21T06_53_59_04_00I6143CFCD_8B2A_40B0_A026_1271CA858521.xml"
    )


def test_repository_url_candidates_add_utc_date_across_midnight():
    """A local-offset ``sent`` that crosses midnight in UTC gets both folders.

    The observed rule is the sent string's own date (372/372 index links), but
    every non-UTC sample sat mid-day, so the crossing case is unverified and the
    UTC folder is offered second rather than guessed at.
    """

    def folders(sent: str) -> list[str]:
        return [
            url.split("/")[3] for url in repository_url_candidates(sent, "urn:oid:X")
        ]

    assert folders("2026-08-22T00:07:04-00:00") == ["2026-08-22"]
    assert folders("2026-08-21T06:53:59-04:00") == ["2026-08-21"]
    assert folders("2026-08-21T21:00:00-04:00") == ["2026-08-21", "2026-08-22"]
    # Naive or unparseable timestamps get the observed rule alone.
    assert folders("2026-08-21T21:00:00") == ["2026-08-21"]
    assert repository_url_candidates("not-a-timestamp", "urn:oid:X") == [
        repository_url("not-a-timestamp", "urn:oid:X")
    ]


@pytest.mark.asyncio
async def test_async_fetch_docs_by_reference_parses_bodies_and_reports_failures():
    """Each reference maps to its parsed document, or to ``None`` on a miss.

    The second candidate URL is tried only after the first fails; a body that
    does not parse and a body nobody serves both come back as ``None`` for the
    coordinator's retry bound to count.
    """
    served_id = "urn:oid:2.49.0.1.124.test.2026.NEW.EN"
    served = repository_url("2026-08-21T12:00:00-00:00", served_id)
    late_first = repository_url("2026-08-21T21:00:00-04:00", "urn:oid:LATE")
    late_second = repository_url(
        "2026-08-21T21:00:00-04:00", "urn:oid:LATE", day="2026-08-22"
    )
    broken = repository_url("2026-08-21T12:00:00-00:00", "urn:oid:BROKEN")
    session = StubSession(
        {
            served: _fixture("eccc_cap_en_new_1.xml"),
            late_second: _fixture("eccc_cap_en_update_1.xml"),
            broken: "<alert><unclosed></alert",
        }
    )

    results = await ECCCProvider().async_fetch_docs_by_reference(
        session,
        [
            ("cap-pac@canada.ca", served_id, "2026-08-21T12:00:00-00:00"),
            ("cap-pac@canada.ca", "urn:oid:LATE", "2026-08-21T21:00:00-04:00"),
            ("cap-pac@canada.ca", "urn:oid:BROKEN", "2026-08-21T12:00:00-00:00"),
            ("cap-pac@canada.ca", "urn:oid:GONE", "2026-08-21T12:00:00-00:00"),
        ],
        cap_content_cache=CAPContentCache(),
    )

    assert results[served_id].identifier == served_id
    assert results["urn:oid:LATE"] is not None
    assert session.requested.index(late_first) < session.requested.index(late_second)
    assert results["urn:oid:BROKEN"] is None
    assert results["urn:oid:GONE"] is None
    assert set(results) == {served_id, "urn:oid:LATE", "urn:oid:BROKEN", "urn:oid:GONE"}


# ---------------------------------------------------------------------------
# CAM freeform threat areas — DLC geocode (issue #172)
# ---------------------------------------------------------------------------
#
# Since 2026-08-11 severe thunderstorm and tornado warnings carry a
# forecaster-drawn threat polygon alongside the legacy zone polygons for every
# zone it touches. The fixture keeps that shape with rectangle geometry: the
# zone ring spans lat 43..44 / lon -82..-80, the threat ring lat 43.4..43.6 /
# lon -81.2..-80.8, so the points below are unambiguous.

_IN_THREAT = (43.5, -81.0)
_IN_ZONE_ONLY = (43.1, -81.9)
_OUTSIDE_ALL = (10.0, 10.0)


def _convective_docs(dlc_status: str = "issued") -> list:
    """The CAM fixture parsed, its DLC value rewritten to ``dlc_status``.

    The literal ``issued`` appears in the fixture only as the DLC geocode
    value, so the rewrite touches nothing else.
    """
    xml = _fixture("eccc_cap_convective_dlc.xml").replace(
        "<value>issued</value>", f"<value>{dlc_status}</value>"
    )
    doc = _parse_cap_alert(xml)
    assert doc is not None
    return [doc]


def test_parse_cap_alert_populates_per_area_blocks():
    """Each <area> keeps its own polygon ↔ geocode pairing; flat fields stay."""
    (doc,) = _convective_docs()
    info = doc.infos[0]
    assert len(info.areas) == 2
    zone, threat = info.areas
    assert zone.area_desc == "London - Parkhill - Eastern Middlesex County"
    assert "layer:EC-MSC-SMC:1.0:CLC" in zone.geocodes
    assert len(zone.polygons) == 1
    assert threat.area_desc == "new active threat area"
    assert threat.geocodes["layer:EC-MSC-SMC:DLC:1.1"] == ["issued"]
    assert len(threat.polygons) == 1
    # The flattened fields are the union of the per-area ones, unchanged.
    assert info.polygons == zone.polygons + threat.polygons
    assert info.geocodes["profile:CAP-CP:Location:0.3"] == ["3539027", "3539033"]


def test_dlc_areas_identifies_the_threat_area():
    (doc,) = _convective_docs()
    pairs = _dlc_areas(doc.infos[0])
    assert len(pairs) == 1
    status, area = pairs[0]
    assert status == "issued"
    assert area.area_desc == "new active threat area"
    # The pre-CAM shape has no DLC geocode anywhere and stays on the old path.
    legacy = _parse_cap_alert(_fixture("eccc_cap_en_new_1.xml"))
    assert legacy is not None
    assert all(_dlc_areas(info) == [] for info in legacy.infos)


def test_gps_ignores_zone_polygons_when_threat_area_present():
    """The issue #172 repro: inside the legacy zone, outside the threat."""
    lat, lon = _IN_ZONE_ONLY
    alerts = build_alerts_from_cap_docs(
        _convective_docs(),
        province="",
        gps_lat=lat,
        gps_lon=lon,
        preferred_lang="en-CA",
    )
    assert alerts == []


def test_gps_inside_threat_area_matches():
    lat, lon = _IN_THREAT
    alerts = build_alerts_from_cap_docs(
        _convective_docs(),
        province="",
        gps_lat=lat,
        gps_lon=lon,
        preferred_lang="en-CA",
    )
    assert len(alerts) == 1
    alert = alerts[0]
    # The en/fr sibling infos still merge into one bilingual alert.
    assert alert.language == "en-CA"
    assert alert.language_alt == "fr-CA"
    # An active DLC token leaves the info-level lifecycle in place.
    assert alert.lifecycle_status == "active"


def test_gps_polygonless_threat_area_fails_open_to_zone_polygons():
    """A DLC area with no usable polygon carries no location to test, so the
    block falls back to the all-polygons path rather than rejecting everyone
    in the zone."""
    xml = _fixture("eccc_cap_convective_dlc.xml").replace(
        "<polygon>43.4,-81.2 43.6,-81.2 43.6,-80.8 43.4,-80.8 43.4,-81.2</polygon>",
        "<polygon>not,a 43.6,-81.2</polygon>",
    )
    doc = _parse_cap_alert(xml)
    assert doc is not None
    # The threat area is still recognised as such; it just has no ring.
    ((_, threat),) = _dlc_areas(doc.infos[0])
    assert threat.polygons == []
    lat, lon = _IN_ZONE_ONLY
    alerts = build_alerts_from_cap_docs(
        [doc], province="", gps_lat=lat, gps_lon=lon, preferred_lang="en-CA"
    )
    assert len(alerts) == 1
    assert alerts[0].lifecycle_status == "active"
    lat, lon = _OUTSIDE_ALL
    assert not doc_matches_region(
        doc, province="", gps_lat=lat, gps_lon=lon, preferred_lang="en-CA"
    )


def test_gps_without_dlc_still_matches_any_polygon():
    """Pre-CAM documents keep the all-polygons behaviour."""
    docs = _docs("eccc_cap_en_new_1.xml")
    alerts = build_alerts_from_cap_docs(
        docs, province="", gps_lat=45.2, gps_lon=-75.7, preferred_lang="en-CA"
    )
    assert len(alerts) == 1


def test_province_mode_unaffected_by_threat_areas():
    """Province granularity keeps the SGC rule; sub-province polygons don't gate."""
    alerts = build_alerts_from_cap_docs(
        _convective_docs(),
        province="ON",
        gps_lat=None,
        gps_lon=None,
        preferred_lang="en-CA",
    )
    assert len(alerts) == 1
    assert alerts[0].lifecycle_status == "active"


@pytest.mark.parametrize("status", ["ended", "cancelled"])
def test_gps_terminal_threat_area_retires_with_that_token(status):
    """A point covered only by a terminal threat area still builds an alert —
    carrying the terminal token, so normalization retires it with a reason
    instead of the entity lingering until ``expires``."""
    lat, lon = _IN_THREAT
    alerts = build_alerts_from_cap_docs(
        _convective_docs(status),
        province="",
        gps_lat=lat,
        gps_lon=lon,
        preferred_lang="en-CA",
    )
    assert len(alerts) == 1
    assert alerts[0].lifecycle_status == status
    assert status in ECCC_TERMINAL_LOCATION_STATUSES


def test_gps_unknown_dlc_token_fails_open_as_active():
    lat, lon = _IN_THREAT
    alerts = build_alerts_from_cap_docs(
        _convective_docs("some_future_token"),
        province="",
        gps_lat=lat,
        gps_lon=lon,
        preferred_lang="en-CA",
    )
    assert len(alerts) == 1
    assert alerts[0].lifecycle_status == "active"


def test_dlc_status_at_prefers_active_area_on_overlap():
    """An ``ended`` polygon overlapping a ``continued`` one is not an all-clear."""
    ring = [[-81.2, 43.4], [-81.2, 43.6], [-80.8, 43.6], [-80.8, 43.4]]
    info = CAPInfoDoc(
        areas=[
            CAPAreaDoc(
                geocodes={"layer:EC-MSC-SMC:DLC:1.1": ["ended"]},
                polygons=[list(ring)],
            ),
            CAPAreaDoc(
                geocodes={"layer:EC-MSC-SMC:DLC:1.1": ["continued"]},
                polygons=[list(ring)],
            ),
        ]
    )
    assert _dlc_status_at(info, 43.5, -81.0) == "continued"
    # Outside every threat area, and without a configured point, there is no
    # per-area signal to apply.
    assert _dlc_status_at(info, 10.0, 10.0) == ""
    assert _dlc_status_at(info, None, None) == ""


def test_doc_matches_region_admits_terminal_threat_area():
    """Streaming admission keeps the document that retires the alert (the
    issue #45 shape, per-area) and still rejects one that never covered the
    point at all."""
    docs_ended = _convective_docs("ended")
    lat, lon = _IN_THREAT
    assert doc_matches_region(
        docs_ended[0],
        province="",
        gps_lat=lat,
        gps_lon=lon,
        preferred_lang="en-CA",
    )
    lat, lon = _IN_ZONE_ONLY
    assert not doc_matches_region(
        docs_ended[0],
        province="",
        gps_lat=lat,
        gps_lon=lon,
        preferred_lang="en-CA",
    )


# ---------------------------------------------------------------------------
# CAM threat areas on real bodies (issue #172)
# ---------------------------------------------------------------------------
#
# The synthetic fixture above pins the rule; these pin it to the feed. Two
# alert ids the reporter received while outside every freeform polygon:
# ``94a8fb0c13a1`` is the CAP body they attached, ``c2081a4c2fdd`` is the
# root of a three-revision chain fetched from rss.alertready.ca on
# 2026-08-23, whose Update carries the two-area-group shape (a live group and
# an ended group per language) the synthetic fixture does not.
#
# Every point below was picked off the real rings, and each test re-asserts
# its geometric premise with the same ray-caster, so a re-fetched fixture
# cannot silently move a point to the other side of a polygon.

_REPORTER_IN_THREAT = (42.97723, -81.39972)
_REPORTER_LONDON_ZONE_ONLY = (42.83904, -81.27106)
# Chain points: inside revision 1's threat polygon, then either inside the
# ended group's polygon of revision 2, or inside its continued polygon.
_CHAIN_ENDED_AT_R2 = (43.12522, -81.46714)
_CHAIN_CONTINUED_AT_R2 = (43.14062, -81.38467)
_CHAIN_IN_R3_ENDED = (43.14057, -81.09492)


def _real_doc(name: str):
    doc = _parse_cap_alert(_fixture(name))
    assert doc is not None
    return doc


def _chain() -> list:
    return [
        _real_doc("eccc_cap_cam_2382287671_alert.xml"),
        _real_doc("eccc_cap_cam_4258489601_update.xml"),
        _real_doc("eccc_cap_cam_0425565047_ended.xml"),
    ]


def _gps_build(docs: list, point: tuple[float, float]) -> list:
    lat, lon = point
    return build_alerts_from_cap_docs(
        docs, province="", gps_lat=lat, gps_lon=lon, preferred_lang="en-CA"
    )


def _legacy_any_polygon_match(doc, point: tuple[float, float]) -> bool:
    """What main did: the point against every polygon of every block."""
    lat, lon = point
    return any(_point_in_polygons(lat, lon, info.polygons) for info in doc.infos)


def _threat_polygons(doc) -> list:
    return [
        ring
        for info in doc.infos
        for _, area in _dlc_areas(info)
        for ring in area.polygons
    ]


def test_reporter_body_reproduces_the_reported_alert_id():
    doc = _real_doc("eccc_cap_cam_1104140223_alert.xml")
    lat, lon = _REPORTER_IN_THREAT
    assert _point_in_polygons(lat, lon, _threat_polygons(doc))
    (alert,) = _gps_build([doc], _REPORTER_IN_THREAT)
    assert alert.id == "94a8fb0c13a1"
    assert alert.lifecycle_status == "active"
    assert (alert.language, alert.language_alt) == ("en-CA", "fr-CA")


def test_event_end_time_is_published_as_ends():
    """``ends`` is the hazard's forecast end, ``expires`` the bulletin's lapse.

    This storm's event ends an hour before its bulletin lapses. A consumer
    needs both to know the difference, so the parameter is surfaced as ``ends``
    and ``expires`` is left as the feed sent it.
    """
    doc = _real_doc("eccc_cap_cam_1104140223_alert.xml")
    (alert,) = _gps_build([doc], _REPORTER_IN_THREAT)
    assert alert.ends == "2026-08-22T22:15:00.000Z"
    assert alert.expires == "2026-08-22T23:14:50-00:00"
    assert alert.to_attributes()["ends"] == "2026-08-22T22:15:00.000Z"


def test_no_event_end_time_leaves_ends_unset():
    """A document without the parameter publishes no ``ends`` attribute."""
    doc = _real_doc("eccc_cap_en_sps.xml")
    alerts = build_alerts_from_cap_docs(
        [doc], province="", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
    )
    assert alerts
    for alert in alerts:
        assert alert.ends is None
        assert "ends" not in alert.to_attributes()


def test_reporter_body_zone_only_point_builds_nothing():
    """The issue #172 report itself: inside a legacy zone, outside the threat."""
    doc = _real_doc("eccc_cap_cam_1104140223_alert.xml")
    lat, lon = _REPORTER_LONDON_ZONE_ONLY
    assert _legacy_any_polygon_match(doc, _REPORTER_LONDON_ZONE_ONLY)
    assert not _point_in_polygons(lat, lon, _threat_polygons(doc))
    assert _gps_build([doc], _REPORTER_LONDON_ZONE_ONLY) == []
    assert not doc_matches_region(
        doc, province="", gps_lat=lat, gps_lon=lon, preferred_lang="en-CA"
    )


def test_reporter_chain_zone_only_point_never_builds():
    """Every revision's zones cover the point; no revision's threat area does."""
    chain = _chain()
    for doc in chain:
        assert _legacy_any_polygon_match(doc, _REPORTER_LONDON_ZONE_ONLY)
        lat, lon = _REPORTER_LONDON_ZONE_ONLY
        assert not _point_in_polygons(lat, lon, _threat_polygons(doc))
    for k in range(1, len(chain) + 1):
        assert _gps_build(chain[:k], _REPORTER_LONDON_ZONE_ONLY) == []


@pytest.mark.parametrize(
    ("point", "status_at_r2"),
    [(_CHAIN_ENDED_AT_R2, "ended"), (_CHAIN_CONTINUED_AT_R2, "active")],
)
def test_reporter_chain_replays_a_point_in_the_initial_threat_area(point, status_at_r2):
    """Revision 1 builds the reported id; revision 2 either ends it (the ended
    group's polygon) or carries it on (the continued polygon); revision 3's
    threat area is elsewhere, so the alert drops out for the store to retire."""
    r1, r2, r3 = _chain()
    (alert,) = _gps_build([r1], point)
    assert alert.id == "c2081a4c2fdd"
    assert alert.lifecycle_status == "active"

    (alert_r2,) = _gps_build([r1, r2], point)
    assert alert_r2.identifier == r2.identifier
    assert alert_r2.lifecycle_status == status_at_r2

    assert _gps_build([r1, r2, r3], point) == []


def test_real_two_group_update_selects_the_group_covering_the_point():
    """Revision 2 holds a live group and an ended group per language; the
    block that speaks for the point is the one whose threat polygon covers
    it, and the non-terminal one wins where both do."""
    r2 = _chain()[1]
    en_blocks = [info for info in r2.infos if info.language == "en-CA"]
    assert [_location_status(info) for info in en_blocks] == ["active", "ended"]
    (ended,) = _gps_build([r2], _CHAIN_ENDED_AT_R2)
    assert ended.lifecycle_status == "ended"
    (live,) = _gps_build([r2], _CHAIN_CONTINUED_AT_R2)
    assert live.lifecycle_status == "active"
    assert live.id != ended.id


def test_real_all_clear_revision_retires_a_point_in_its_ended_threat_area():
    r3 = _chain()[2]
    lat, lon = _CHAIN_IN_R3_ENDED
    assert _point_in_polygons(lat, lon, _threat_polygons(r3))
    (alert,) = _gps_build([r3], _CHAIN_IN_R3_ENDED)
    assert alert.lifecycle_status == "ended"
    assert doc_matches_region(
        r3, province="", gps_lat=lat, gps_lon=lon, preferred_lang="en-CA"
    )


# ---------------------------------------------------------------------------
# CAM threat polygon as the published geometry (issue #178)
# ---------------------------------------------------------------------------
#
# Issue #172 moved the location *test* onto the threat polygons; these pin
# the published *geometry* there too, so a map card draws the forecaster's
# ring instead of every zone it touches. Zone identity survives in
# ``area_desc`` and the CLC/SGC geocodes; only the reconstructible zone
# rings are dropped. Every threat ring in the real fixtures arrives closed,
# so the counts below are exactly the feed's vertex counts.


def _outer_ring_counts(geometry: dict) -> list[int]:
    if geometry["type"] == "Polygon":
        return [len(geometry["coordinates"][0])]
    assert geometry["type"] == "MultiPolygon"
    return [len(poly[0]) for poly in geometry["coordinates"]]


def test_reporter_body_publishes_one_threat_ring_not_the_zone_union():
    """The #178 shape: one closed 9-point ring, not two zone rings plus it."""
    doc = _real_doc("eccc_cap_cam_1104140223_alert.xml")
    info = doc.infos[0]
    assert len(info.polygons) == 3  # the union the geometry used to be
    (alert,) = _gps_build([doc], _REPORTER_IN_THREAT)
    assert alert.geometry is not None
    assert _outer_ring_counts(alert.geometry) == [9]
    ((_, threat),) = _dlc_areas(info)
    assert alert.geometry == geometry_from_polygons(threat.polygons)


def test_update_body_publishes_issued_and_continued_rings_together():
    """An update carrying both an ``issued`` and a ``continued`` threat area
    (176 of 404 live DLC infos) publishes their union."""
    r2 = _chain()[1]
    (alert,) = _gps_build([r2], _CHAIN_CONTINUED_AT_R2)
    assert alert.geometry is not None
    assert _outer_ring_counts(alert.geometry) == [8, 7]


def test_ended_body_publishes_the_ended_threat_ring():
    """Terminal threat areas still shape the retiring document's geometry."""
    r3 = _chain()[2]
    (alert,) = _gps_build([r3], _CHAIN_IN_R3_ENDED)
    assert alert.lifecycle_status == "ended"
    assert alert.geometry is not None
    assert _outer_ring_counts(alert.geometry) == [8]


def test_province_mode_publishes_the_threat_geometry_too():
    """The SGC rule still decides the match; the threat rings decide the
    shape — the threat is where the weather is at any granularity."""
    doc = _real_doc("eccc_cap_cam_1104140223_alert.xml")
    (alert,) = build_alerts_from_cap_docs(
        [doc], province="ON", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
    )
    assert alert.geometry is not None
    assert _outer_ring_counts(alert.geometry) == [9]


def test_polygonless_threat_area_keeps_the_union_geometry():
    """Fail-open mirrors the matching rule: a DLC ring that cannot be a
    polygon leaves the geometry on the all-polygons path."""
    xml = _fixture("eccc_cap_convective_dlc.xml").replace(
        "<polygon>43.4,-81.2 43.6,-81.2 43.6,-80.8 43.4,-80.8 43.4,-81.2</polygon>",
        "<polygon>not,a 43.6,-81.2</polygon>",
    )
    doc = _parse_cap_alert(xml)
    assert doc is not None
    lat, lon = _IN_ZONE_ONLY
    (alert,) = build_alerts_from_cap_docs(
        [doc], province="", gps_lat=lat, gps_lon=lon, preferred_lang="en-CA"
    )
    assert alert.geometry == geometry_from_shapes(doc.infos[0].polygons, [])


def test_pre_cam_document_keeps_the_union_geometry():
    doc = _real_doc("eccc_cap_en_new_1.xml")
    (alert,) = build_alerts_from_cap_docs(
        [doc], province="", gps_lat=None, gps_lon=None, preferred_lang="en-CA"
    )
    en_info = next(i for i in doc.infos if i.language == "en-CA")
    assert en_info.polygons
    assert alert.geometry == geometry_from_shapes(en_info.polygons, [])


@pytest.mark.asyncio
async def test_feed_parse_and_envelope_prefilter_run_off_the_event_loop(monkeypatch):
    """A busy national feed is ~6 MB with ~310,000 polygon vertices; on a Pi
    CM4 the parse and pre-filter held the loop ~2.4 s per poll (#373)."""
    import threading

    loop_thread = threading.get_ident()
    threads: dict[str, int] = {}
    real_parse, real_prefilter = _eccc_mod._parse_feed, _eccc_mod._prefilter_entries

    def parse(text):
        threads["parse"] = threading.get_ident()
        return real_parse(text)

    def prefilter(*args):
        threads["prefilter"] = threading.get_ident()
        return real_prefilter(*args)

    monkeypatch.setattr(_eccc_mod, "_parse_feed", parse)
    monkeypatch.setattr(_eccc_mod, "_prefilter_entries", prefilter)
    session = StubSession(
        {"https://rss.alertready.ca/": _atom_xml(), **_cap_responses()}
    )
    alerts = await ECCCProvider().async_fetch(
        session, {"province": "ON"}, {"language": "en-CA", "feed_source": "alertready"}
    )
    assert alerts  # the pipeline still produces alerts end to end
    assert set(threads) == {"parse", "prefilter"}
    assert loop_thread not in threads.values()
