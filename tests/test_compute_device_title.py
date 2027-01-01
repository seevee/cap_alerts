"""Tests for ``_compute_device_title`` across all provider/filter modes."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from custom_components.cap_alerts.const import (
    CONF_COUNTRY,
    CONF_COUNTRY_ENTITY,
    CONF_GPS_LOC,
    CONF_PROVIDER,
    CONF_PROVINCE,
    CONF_REGION_LABELS,
    CONF_REGIONS,
    CONF_SOURCE_ID,
    CONF_TRACKER_ENTITY,
    CONF_ZONE_ID,
    DOMAIN,
)
from custom_components.cap_alerts.flows.common import (
    _compute_device_title as _compute,
)
from custom_components.cap_alerts.flows.common import retitle_gps_entry
from custom_components.cap_alerts.providers import ProviderError
from custom_components.cap_alerts.providers.nws import NWSProvider
from tests.ha_testing import MockConfigEntry

# --- NWS ---------------------------------------------------------------------


def test_nws_zone_title():
    assert (
        _compute({CONF_PROVIDER: "nws", CONF_ZONE_ID: "ALC001"})
        == "CAP Alerts NWS (ALC001)"
    )


def test_nws_gps_title():
    assert (
        _compute({CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7,-74.0"})
        == "CAP Alerts NWS (location)"
    )


def test_nws_tracker_title():
    assert (
        _compute({CONF_PROVIDER: "nws", CONF_TRACKER_ENTITY: "device_tracker.phone"})
        == "CAP Alerts NWS (phone)"
    )


# --- ECCC --------------------------------------------------------------------


def test_eccc_province_title():
    assert (
        _compute({CONF_PROVIDER: "eccc", CONF_PROVINCE: "ON"}) == "CAP Alerts ECCC (ON)"
    )


def test_eccc_gps_title():
    assert (
        _compute({CONF_PROVIDER: "eccc", CONF_GPS_LOC: "45.4,-75.7"})
        == "CAP Alerts ECCC (location)"
    )


def test_eccc_tracker_title():
    assert (
        _compute({CONF_PROVIDER: "eccc", CONF_TRACKER_ENTITY: "device_tracker.phone"})
        == "CAP Alerts ECCC (phone)"
    )


# --- MeteoAlarm --------------------------------------------------------------


def test_meteoalarm_country_only_uses_friendly_name():
    assert (
        _compute({CONF_PROVIDER: "meteoalarm", CONF_COUNTRY: "DE"})
        == "CAP Alerts METEOALARM (Germany)"
    )


def test_meteoalarm_gps_polygon_title():
    data = {
        CONF_PROVIDER: "meteoalarm",
        CONF_COUNTRY: "DE",
        CONF_GPS_LOC: "52.52,13.405",
    }
    assert _compute(data) == "CAP Alerts METEOALARM (location)"


def test_meteoalarm_region_picker_single():
    data = {
        CONF_PROVIDER: "meteoalarm",
        CONF_COUNTRY: "DE",
        CONF_REGIONS: ["DE100"],
        CONF_REGION_LABELS: {"DE100": "Erzgebirgskreis"},
    }
    assert _compute(data) == "CAP Alerts METEOALARM (DE — Erzgebirgskreis)"


def test_meteoalarm_region_picker_multi():
    data = {
        CONF_PROVIDER: "meteoalarm",
        CONF_COUNTRY: "DE",
        CONF_REGIONS: ["DE100", "DE200", "DE300"],
        CONF_REGION_LABELS: {
            "DE100": "Saxony",
            "DE200": "Bavaria",
            "DE300": "Hesse",
        },
    }
    # Bavaria sorts alphabetically first; +2 more.
    assert _compute(data) == "CAP Alerts METEOALARM (DE — Bavaria +2)"


def test_meteoalarm_region_picker_counts_regions_not_labels():
    # An entry written before every selection was labeled can carry fewer
    # labels than regions; the "+N" must count the authoritative selection.
    data = {
        CONF_PROVIDER: "meteoalarm",
        CONF_COUNTRY: "DE",
        CONF_REGIONS: ["DE100", "DE200", "DE300"],
        CONF_REGION_LABELS: {"DE100": "Saxony", "DE200": "Bavaria"},
    }
    assert _compute(data) == "CAP Alerts METEOALARM (DE — Bavaria +2)"


def test_meteoalarm_region_picker_legacy_no_labels():
    data = {
        CONF_PROVIDER: "meteoalarm",
        CONF_COUNTRY: "DE",
        CONF_REGIONS: ["DE100", "DE200", "DE300"],
    }
    assert _compute(data) == "CAP Alerts METEOALARM (Germany — 3 regions)"


def test_meteoalarm_tracker_title():
    # Part A tracker mode carries a fixed country + tracker; title is the bare
    # tracker name, matching the GPS-polygon mode's location-only title.
    data = {
        CONF_PROVIDER: "meteoalarm",
        CONF_COUNTRY: "DE",
        CONF_TRACKER_ENTITY: "device_tracker.phone",
    }
    assert _compute(data) == "CAP Alerts METEOALARM (phone)"


def test_meteoalarm_country_source_title():
    # Part B fully-mobile mode has no static country; title reads "auto: <name>".
    data = {
        CONF_PROVIDER: "meteoalarm",
        CONF_TRACKER_ENTITY: "device_tracker.van",
        CONF_COUNTRY_ENTITY: "sensor.geolocator_country",
    }
    assert _compute(data) == "CAP Alerts METEOALARM (auto: van)"


# --- WMO ---------------------------------------------------------------------


def test_wmo_country_wide_uses_source_name():
    assert (
        _compute({CONF_PROVIDER: "wmo", CONF_SOURCE_ID: "mx-smn-es"})
        == "CAP Alerts WMO (Mexico (SMN, Spanish))"
    )


def test_wmo_gps_follows_the_source_name():
    data = {
        CONF_PROVIDER: "wmo",
        CONF_SOURCE_ID: "mx-smn-es",
        CONF_GPS_LOC: "19.4326,-99.1332",
    }
    assert _compute(data) == "CAP Alerts WMO (Mexico (SMN, Spanish) (location))"


def test_wmo_unlisted_source_falls_back_to_id():
    assert (
        _compute({CONF_PROVIDER: "wmo", CONF_SOURCE_ID: "xx-foo-en"})
        == "CAP Alerts WMO (xx-foo-en)"
    )


def test_wmo_tracker_title():
    # WMO nests the tracker name inside the source name, mirroring WMO GPS.
    data = {
        CONF_PROVIDER: "wmo",
        CONF_SOURCE_ID: "mx-smn-es",
        CONF_TRACKER_ENTITY: "device_tracker.phone",
    }
    assert _compute(data) == "CAP Alerts WMO (Mexico (SMN, Spanish) (phone))"


# --- BBK ---------------------------------------------------------------------


def test_bbk_region_title():
    assert (
        _compute({CONF_PROVIDER: "bbk", CONF_ZONE_ID: "095640000000"})
        == "CAP Alerts BBK (095640000000)"
    )


def test_bbk_gps_title():
    assert (
        _compute({CONF_PROVIDER: "bbk", CONF_GPS_LOC: "52.52,13.405"})
        == "CAP Alerts BBK (location)"
    )


# --- AU ----------------------------------------------------------------------


def test_au_state_title():
    # The state rides on the province key, so the ECCC branch names it.
    assert (
        _compute({CONF_PROVIDER: "au", CONF_PROVINCE: "NSW"}) == "CAP Alerts AU (NSW)"
    )


# --- GDACS -------------------------------------------------------------------


def test_gdacs_global_title():
    # The feed is worldwide, so a scope-less entry is complete, not "Unknown".
    assert _compute({CONF_PROVIDER: "gdacs"}) == "CAP Alerts GDACS (Global)"


def test_gdacs_gps_title():
    assert (
        _compute({CONF_PROVIDER: "gdacs", CONF_GPS_LOC: "35.6762,139.6503"})
        == "CAP Alerts GDACS (location)"
    )


def test_gdacs_tracker_title():
    # Must not read as "Global": the tracker case comes before the GPS default.
    assert (
        _compute({CONF_PROVIDER: "gdacs", CONF_TRACKER_ENTITY: "device_tracker.phone"})
        == "CAP Alerts GDACS (phone)"
    )


# --- Fallback ----------------------------------------------------------------


def test_unrecognized_data_falls_back_to_unknown():
    """No flow produces this today, but a provider added without a title case
    would, and the entry still needs a name it can be renamed from."""
    assert _compute({CONF_PROVIDER: "nws"}) == "CAP Alerts NWS (Unknown)"


# --- GeoSphere ---------------------------------------------------------------


def test_geosphere_gps_title():
    assert (
        _compute({CONF_PROVIDER: "geosphere", CONF_GPS_LOC: "48.2082,16.3738"})
        == "CAP Alerts GEOSPHERE (location)"
    )


# --- TWC ---------------------------------------------------------------------


def test_twc_region_title():
    assert (
        _compute({CONF_PROVIDER: "twc", CONF_PROVINCE: "HI"}) == "CAP Alerts TWC (HI)"
    )


# --- An entry by coordinates is not named for them ----------------------------

_BY_GPS = [
    {CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"},
    {CONF_PROVIDER: "eccc", CONF_GPS_LOC: "45.4,-75.7"},
    {CONF_PROVIDER: "meteoalarm", CONF_COUNTRY: "DE", CONF_GPS_LOC: "52.52,13.405"},
    {CONF_PROVIDER: "wmo", CONF_SOURCE_ID: "mx-smn-es", CONF_GPS_LOC: "19.43,-99.13"},
    {CONF_PROVIDER: "bbk", CONF_GPS_LOC: "52.52,13.405"},
    {CONF_PROVIDER: "gdacs", CONF_GPS_LOC: "35.6762,139.6503"},
    {CONF_PROVIDER: "geosphere", CONF_GPS_LOC: "48.2082,16.3738"},
]


@pytest.mark.parametrize("data", _BY_GPS, ids=lambda data: data[CONF_PROVIDER])
def test_no_title_holds_a_coordinate(data):
    title = _compute(data)
    assert "(location)" in title
    for part in data[CONF_GPS_LOC].split(","):
        assert part.lstrip("-") not in title
    # The title such an entry had before, which is how one is recognised.
    assert data[CONF_GPS_LOC] in _compute(data, coordinates=True)


@pytest.mark.parametrize("data", _BY_GPS, ids=lambda data: data[CONF_PROVIDER])
async def test_an_entry_still_named_for_its_coordinates_is_renamed(hass, data):
    entry = MockConfigEntry(
        domain=DOMAIN, title=_compute(data, coordinates=True), data=data
    )
    entry.add_to_hass(hass)

    assert retitle_gps_entry(hass, entry)

    assert entry.title == _compute(data)
    assert not retitle_gps_entry(hass, entry)  # once


@pytest.mark.parametrize(
    ("title", "data"),
    [
        # A name the user gave it, even one with the coordinates in it.
        ("Cabin", _BY_GPS[0]),
        ("CAP Alerts NWS (40.7128,-74.006) ", _BY_GPS[0]),
        # Located some other way: nothing in the name to take out.
        ("CAP Alerts NWS (OHZ049)", {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"}),
        (
            "CAP Alerts NWS (phone)",
            {CONF_PROVIDER: "nws", CONF_TRACKER_ENTITY: "device_tracker.phone"},
        ),
        # Not an entry this could have made.
        ("CAP Alerts NWS (40.7128,-74.006)", {CONF_GPS_LOC: "40.7128,-74.006"}),
    ],
)
async def test_any_other_title_is_left_alone(hass, title, data):
    entry = MockConfigEntry(domain=DOMAIN, title=title, data=data)
    entry.add_to_hass(hass)

    assert not retitle_gps_entry(hass, entry)

    assert entry.title == title


async def test_setup_renames_the_entry_before_anything_names_it(
    hass, enable_custom_integrations, caplog
):
    """Home Assistant prints the title when the first fetch fails, which is
    the line that reaches a bug report."""
    data = {CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"}
    # Two of them, so that the warning about a duplicate names one as well.
    entries = [
        MockConfigEntry(
            domain=DOMAIN, title=_compute(data, coordinates=True), data=data
        )
        for _ in range(2)
    ]

    async def fails(*_args, **_kwargs):
        raise ProviderError("NWS: for the test")

    with (
        patch.object(NWSProvider, "async_fetch", fails),
        caplog.at_level(logging.DEBUG),
    ):
        for entry in entries:
            entry.add_to_hass(hass)
            assert not await hass.config_entries.async_setup(entry.entry_id)
            await hass.async_block_till_done()

    assert [entry.title for entry in entries] == ["CAP Alerts NWS (location)"] * 2
    assert "duplicates" in caplog.text
    assert "CAP Alerts NWS (location)" in caplog.text  # the line is there
    assert "40.7128" not in caplog.text and "74.006" not in caplog.text
