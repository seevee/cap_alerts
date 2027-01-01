"""Validating a scope before the entry exists (issue #131).

The flow used to check syntax and stop there. A well-formed typo — `OHZ999`
matches the zone pattern and does not exist — created an entry that set up
cleanly, polled forever and never produced an alert, with no signal to the
user that anything was wrong.

Each provider answers with the cheapest authoritative request it has, and
"does this scope resolve" is the question, not "is the service up".
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from custom_components.cap_alerts.const import (
    CONF_COUNTRY,
    CONF_GPS_LOC,
    CONF_PROVINCE,
    CONF_SOURCE_ID,
    CONF_TRACKER_ENTITY,
    CONF_ZONE_ID,
    WMO_SOURCES_URL,
)
from custom_components.cap_alerts.providers import get_provider
from tests.conftest import StubSession

DOMAIN = "cap_alerts"
_ZONES = "https://api.weather.gov/zones"
_POINTS = "https://api.weather.gov/points"
_MA_FRANCE = "https://feeds.meteoalarm.org/api/v1/warnings/feeds-france"
_WMO_RSS = "https://severeweather.wmo.int/v2/cap-alerts/mx-smn-es/rss.xml"
_WMO_TH_RSS = "https://severeweather.wmo.int/v2/cap-alerts/th-tmd-en/rss.xml"
_WMO_TMD_FEED = "https://www.tmd.go.th/en/api/xml/CAP"
_WMO_REGISTRY = (Path(__file__).parent / "fixtures" / "wmo_sources.json").read_text(
    encoding="utf-8"
)


def _zone_collection(*ids: str) -> str:
    return json.dumps(
        {
            "type": "FeatureCollection",
            "features": [{"properties": {"id": zone}} for zone in ids],
        }
    )


async def _validate(provider: str, config: dict) -> str | None:
    return await get_provider(provider).async_validate_config(
        StubSession(_RESPONSES), config, user_agent="test"
    )


_RESPONSES: dict = {}


# ---------------------------------------------------------------------------
# NWS — the zone has to be one NWS publishes
# ---------------------------------------------------------------------------


async def test_a_published_zone_validates():
    _RESPONSES.clear()
    _RESPONSES[f"{_ZONES}?id=OHZ049"] = _zone_collection("OHZ049")
    assert await _validate("nws", {CONF_ZONE_ID: "OHZ049"}) is None


async def test_a_well_formed_zone_that_does_not_exist_is_rejected():
    """The case the regex cannot catch, and the reason this issue exists."""
    _RESPONSES.clear()
    _RESPONSES[f"{_ZONES}?id=OHZ999"] = _zone_collection()
    assert await _validate("nws", {CONF_ZONE_ID: "OHZ999"}) == "unknown_zone"


async def test_one_bad_zone_in_a_list_fails_the_list():
    _RESPONSES.clear()
    # One request covers the list, and NWS answers only for what it knows.
    _RESPONSES[f"{_ZONES}?id=OHZ049,OHZ999"] = _zone_collection("OHZ049")
    assert await _validate("nws", {CONF_ZONE_ID: "OHZ049,OHZ999"}) == "unknown_zone"


async def test_nws_service_failure_is_not_a_bad_zone():
    _RESPONSES.clear()
    _RESPONSES[f"{_ZONES}?id=OHZ049"] = (503, "")
    assert await _validate("nws", {CONF_ZONE_ID: "OHZ049"}) == "cannot_connect"


async def test_nws_tracker_mode_is_not_checkable():
    """A tracker is supposed to move, so there is no scope to test at setup."""
    session = StubSession({})
    result = await get_provider("nws").async_validate_config(
        session, {CONF_TRACKER_ENTITY: "device_tracker.phone"}, user_agent="test"
    )
    assert result is None
    assert session.requested == []


# ---------------------------------------------------------------------------
# NWS GPS — the point has to be one NWS serves (issue #160)
# ---------------------------------------------------------------------------


async def test_a_served_point_validates():
    _RESPONSES.clear()
    _RESPONSES[f"{_POINTS}/40.0,-74.0"] = "{}"
    assert await _validate("nws", {CONF_GPS_LOC: "40.0,-74.0"}) is None


async def test_a_point_outside_the_nws_domain_is_rejected():
    """Geneva: well-formed, one Submit away since the #159 prefill, unserved."""
    _RESPONSES.clear()
    _RESPONSES[f"{_POINTS}/46.2044,6.1432"] = (404, "")
    assert (
        await _validate("nws", {CONF_GPS_LOC: "46.2044,6.1432"}) == "point_not_served"
    )


async def test_a_water_point_is_not_rejected():
    """US marine zones answer ``/points/`` with 200, so 404 is safe to trust.

    Probed 2026-08-21: near-shore, Great Lakes, bays, and offshore zones out
    to ~80 nm all resolve (this point is AMZ152, off Cape Hatteras). Only
    genuinely out-of-domain water 404s, and ``alerts?point=`` rejects those
    same points with 400, so nothing pollable is turned away.
    """
    _RESPONSES.clear()
    _RESPONSES[f"{_POINTS}/35.25,-75.35"] = "{}"
    assert await _validate("nws", {CONF_GPS_LOC: "35.25,-75.35"}) is None


async def test_nws_service_failure_is_not_a_bad_point():
    _RESPONSES.clear()
    _RESPONSES[f"{_POINTS}/40.0,-74.0"] = (503, "")
    assert await _validate("nws", {CONF_GPS_LOC: "40.0,-74.0"}) == "cannot_connect"


async def test_high_precision_coordinates_query_the_rounded_point():
    """``/points/`` 301s more than four decimals; the validator rounds first."""
    _RESPONSES.clear()
    _RESPONSES[f"{_POINTS}/39.7392,-104.9903"] = "{}"
    session = StubSession(_RESPONSES)
    result = await get_provider("nws").async_validate_config(
        session, {CONF_GPS_LOC: "39.739236,-104.990251"}, user_agent="test"
    )
    assert result is None
    assert session.requested == [f"{_POINTS}/39.7392,-104.9903"]


async def test_a_malformed_point_is_not_this_checks_problem():
    """Shape belongs to ``_validate_gps``; the validator asks nothing."""
    session = StubSession({})
    result = await get_provider("nws").async_validate_config(
        session, {CONF_GPS_LOC: "not,a-point"}, user_agent="test"
    )
    assert result is None
    assert session.requested == []


# ---------------------------------------------------------------------------
# ECCC — local, since the feed is national
# ---------------------------------------------------------------------------


async def test_a_known_province_validates():
    assert await _validate("eccc", {CONF_PROVINCE: "AB"}) is None


async def test_an_unknown_province_is_rejected_without_a_request():
    session = StubSession({})
    result = await get_provider("eccc").async_validate_config(
        session, {CONF_PROVINCE: "ZZ"}, user_agent="test"
    )
    assert result == "invalid_province"
    assert session.requested == []


# ---------------------------------------------------------------------------
# MeteoAlarm — the country still has to have a feed
# ---------------------------------------------------------------------------


async def test_a_country_with_a_live_feed_validates():
    _RESPONSES.clear()
    _RESPONSES[_MA_FRANCE] = "{}"
    assert await _validate("meteoalarm", {CONF_COUNTRY: "FR"}) is None


async def test_a_country_whose_feed_is_gone_is_rejected():
    _RESPONSES.clear()
    _RESPONSES[_MA_FRANCE] = (404, "")
    assert await _validate("meteoalarm", {CONF_COUNTRY: "FR"}) == "unknown_country_feed"


async def test_meteoalarm_mobile_mode_has_no_country_to_check():
    """Fully-mobile resolves a country per poll, so there is none at setup."""
    _RESPONSES.clear()
    assert await _validate("meteoalarm", {}) is None


# ---------------------------------------------------------------------------
# WMO — the mirror or the authority's own feed has to serve the source
# ---------------------------------------------------------------------------


async def test_a_mirrored_source_validates():
    _RESPONSES.clear()
    _RESPONSES[_WMO_RSS] = "<rss/>"
    assert await _validate("wmo", {CONF_SOURCE_ID: "mx-smn-es"}) is None
    # The mirror answered; the registry was never needed.


async def test_validate_mirror_down_accepts_resolved_source():
    """#302: the mirror 404s during an outage, TMD's own feed is fine."""
    _RESPONSES.clear()
    _RESPONSES[_WMO_TH_RSS] = (404, "")
    _RESPONSES[WMO_SOURCES_URL] = _WMO_REGISTRY
    _RESPONSES[_WMO_TMD_FEED] = "<rss/>"
    assert await _validate("wmo", {CONF_SOURCE_ID: "th-tmd-en"}) is None


async def test_validate_mirror_and_feed_down_is_cannot_connect():
    """An outage is an outage, not a claim that the source does not exist."""
    _RESPONSES.clear()
    _RESPONSES[_WMO_TH_RSS] = (404, "")
    _RESPONSES[WMO_SOURCES_URL] = _WMO_REGISTRY
    _RESPONSES[_WMO_TMD_FEED] = (503, "")
    assert await _validate("wmo", {CONF_SOURCE_ID: "th-tmd-en"}) == "cannot_connect"


async def test_validate_feed_that_is_not_xml_is_cannot_connect():
    _RESPONSES.clear()
    _RESPONSES[_WMO_TH_RSS] = (404, "")
    _RESPONSES[WMO_SOURCES_URL] = _WMO_REGISTRY
    _RESPONSES[_WMO_TMD_FEED] = "<html>not a feed"
    assert await _validate("wmo", {CONF_SOURCE_ID: "th-tmd-en"}) == "cannot_connect"


async def test_validate_registry_down_is_cannot_connect():
    _RESPONSES.clear()
    _RESPONSES[_WMO_TH_RSS] = (404, "")
    assert await _validate("wmo", {CONF_SOURCE_ID: "th-tmd-en"}) == "cannot_connect"


async def test_validate_no_record_is_unknown_source():
    """Only a registry that answers and has no record blames the id."""
    _RESPONSES.clear()
    _RESPONSES["https://severeweather.wmo.int/v2/cap-alerts/zz-nobody-en/rss.xml"] = (
        404,
        "",
    )
    _RESPONSES[WMO_SOURCES_URL] = _WMO_REGISTRY
    assert (
        await _validate("wmo", {CONF_SOURCE_ID: "zz-nobody-en"}) == "unknown_wmo_source"
    )


async def test_validate_other_mirror_error_is_cannot_connect():
    _RESPONSES.clear()
    _RESPONSES[_WMO_RSS] = (503, "")
    _RESPONSES[WMO_SOURCES_URL] = (503, "")
    assert await _validate("wmo", {CONF_SOURCE_ID: "mx-smn-es"}) == "cannot_connect"


async def test_validate_without_a_source_asks_nothing():
    _RESPONSES.clear()
    assert await _validate("wmo", {}) is None


# ---------------------------------------------------------------------------
# GDACS — the scope is the planet
# ---------------------------------------------------------------------------


async def test_gdacs_validates_without_asking_anything():
    session = StubSession({})
    assert (
        await get_provider("gdacs").async_validate_config(
            session, {CONF_GPS_LOC: "1.0,2.0"}, user_agent="test"
        )
        is None
    )
    assert session.requested == []


# ---------------------------------------------------------------------------
# BBK — the dashboard has to know the district
# ---------------------------------------------------------------------------

_BBK_DASHBOARD = "https://warnung.bund.de/api31/dashboard/095640000000.json"


async def test_a_known_district_validates_even_when_quiet():
    _RESPONSES.clear()
    _RESPONSES[_BBK_DASHBOARD] = "[]"
    assert await _validate("bbk", {CONF_ZONE_ID: "095640000000"}) is None


async def test_an_unknown_district_is_rejected():
    _RESPONSES.clear()
    _RESPONSES[_BBK_DASHBOARD] = (404, "")
    assert (
        await _validate("bbk", {CONF_ZONE_ID: "095640000000"}) == "unknown_bbk_region"
    )


async def test_a_dashboard_error_is_cannot_connect():
    _RESPONSES.clear()
    _RESPONSES[_BBK_DASHBOARD] = (503, "")
    assert await _validate("bbk", {CONF_ZONE_ID: "095640000000"}) == "cannot_connect"


async def test_au_state_scopes_ask_nothing():
    """The state is a closed list and the feed is fixed; nothing to check."""
    session = StubSession({})
    assert (
        await get_provider("au").async_validate_config(
            session, {CONF_PROVINCE: "NSW"}, user_agent="test"
        )
        is None
    )
    assert session.requested == []


async def test_bbk_gps_scopes_ask_nothing():
    session = StubSession({})
    assert (
        await get_provider("bbk").async_validate_config(
            session, {CONF_GPS_LOC: "52.52,13.405"}, user_agent="test"
        )
        is None
    )
    assert session.requested == []


# ---------------------------------------------------------------------------
# Through the flow
# ---------------------------------------------------------------------------


@pytest.mark.validate_scope
@pytest.mark.asyncio
async def test_the_form_reports_an_unknown_zone(
    hass, aioclient_mock, enable_custom_integrations
):
    aioclient_mock.get(f"{_ZONES}?id=OHZ999", text=_zone_collection())

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws_zone"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ZONE_ID: "OHZ999"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "unknown_zone"}
    assert not hass.config_entries.async_entries(DOMAIN)


@pytest.mark.validate_scope
@pytest.mark.asyncio
async def test_a_validated_zone_still_creates_the_entry(
    hass, aioclient_mock, enable_custom_integrations
):
    aioclient_mock.get(f"{_ZONES}?id=OHZ049", text=_zone_collection("OHZ049"))

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws_zone"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ZONE_ID: "OHZ049"}
    )

    assert result["type"] == "create_entry"
    assert result["result"].unique_id == "nws:zone:OHZ049"


@pytest.mark.validate_scope
@pytest.mark.asyncio
async def test_an_unreachable_service_does_not_block_setup_permanently(
    hass, aioclient_mock, enable_custom_integrations
):
    """Failure to answer is not evidence the scope is bad — retry, don't refuse."""
    import aiohttp

    aioclient_mock.get(f"{_ZONES}?id=OHZ049", exc=aiohttp.ClientError("boom"))

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws_zone"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ZONE_ID: "OHZ049"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.validate_scope
@pytest.mark.asyncio
async def test_reconfigure_reports_an_unknown_zone_too(
    hass, aioclient_mock, enable_custom_integrations
):
    """The same typo is just as wrong on an edit as on setup."""
    from tests.ha_testing import MockConfigEntry

    aioclient_mock.get(f"{_ZONES}?id=OHZ999", text=_zone_collection())
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"provider": "nws", CONF_ZONE_ID: "OHZ049"},
        unique_id="nws:zone:OHZ049",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    for step in ("reconfigure_nws", "reconfigure_nws_zone"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": step}
        )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_ZONE_ID: "OHZ999"}
    )

    assert result["type"] == "form"
    assert result["errors"] == {"base": "unknown_zone"}
    # The entry keeps the scope it had.
    assert entry.data[CONF_ZONE_ID] == "OHZ049"


@pytest.mark.validate_scope
@pytest.mark.asyncio
async def test_the_form_reports_an_unserved_point(
    hass, aioclient_mock, enable_custom_integrations
):
    """The prefill made this a one-click dead entry; now the form says why."""
    aioclient_mock.get(f"{_POINTS}/46.2044,6.1432", status=404)

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws_gps_loc"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_GPS_LOC: "46.2044,6.1432"}
    )
    # Nothing has been asked of NWS yet: the point is checked once the
    # lookup question says it may be sent (#316).
    assert aioclient_mock.call_count == 0
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws_lookup_point"}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "nws_gps_loc"
    assert result["errors"] == {"base": "point_not_served"}
    assert not hass.config_entries.async_entries(DOMAIN)


@pytest.mark.validate_scope
@pytest.mark.asyncio
async def test_a_validated_point_still_creates_the_entry(
    hass, aioclient_mock, enable_custom_integrations
):
    aioclient_mock.get(f"{_POINTS}/40.0,-74.0", text="{}")

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws_gps_loc"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_GPS_LOC: "40.0,-74.0"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "nws_lookup_point"}
    )

    assert result["type"] == "create_entry"
    assert result["result"].unique_id == "nws:gps:40.0,-74.0"


@pytest.mark.validate_scope
@pytest.mark.asyncio
async def test_reconfigure_reports_an_unserved_point_too(
    hass, aioclient_mock, enable_custom_integrations
):
    """Moving an entry outside the domain is just as wrong as setting one up."""
    from tests.ha_testing import MockConfigEntry

    aioclient_mock.get(f"{_POINTS}/46.2044,6.1432", status=404)
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"provider": "nws", CONF_GPS_LOC: "40.0,-74.0"},
        unique_id="nws:gps:40.0,-74.0",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    for step in ("reconfigure_nws", "reconfigure_nws_gps_loc"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": step}
        )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_GPS_LOC: "46.2044,6.1432"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "reconfigure_nws_lookup_point"}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "reconfigure_nws_gps_loc"
    assert result["errors"] == {"base": "point_not_served"}
    # The entry keeps the scope it had.
    assert entry.data[CONF_GPS_LOC] == "40.0,-74.0"
