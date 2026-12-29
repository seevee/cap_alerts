"""The NWS lookup question in setup, reconfigure and the options (#316).

An entry located by coordinates or a tracker is asked what Home Assistant
should ask the National Weather Service: the exact position, or the region
around it. These tests hold three things. The question comes before any
request that carries the position. The region answer is checked against the
zone dataset on this system and never with NWS. And the options that go with
the region lookup are shown to the entries they apply to, stored in
kilometres, and asked about again when the distance is wide.

The dataset is stood in for by the lattice the local-mode tests use, squares
from 36 N, 80 W, with the position of ``_HOME`` inside it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.cap_alerts.const import (
    CONF_GPS_LOC,
    CONF_HYSTERESIS_PCT,
    CONF_LOCAL_ZONES,
    CONF_PROVIDER,
    CONF_RADIUS_KM,
    CONF_REMEMBER_LOCKS,
    CONF_TRACKER_ENTITY,
    CONF_ZONE_ID,
)
from custom_components.cap_alerts.flows import nws as nws_flow
from custom_components.cap_alerts.flows.nws import CONF_RADIUS
from custom_components.cap_alerts.providers import nws_zone_data
from custom_components.cap_alerts.providers.nws_local import async_local_scope_error
from custom_components.cap_alerts.providers.nws_zone_data import (
    REASON_MISSING,
    ZoneDataUnavailableError,
    async_get_zone_data,
)
from custom_components.cap_alerts.providers.nws_zones import ZoneSet
from tests.ha_testing import MockConfigEntry
from tests.test_nws_matching import _lattice

DOMAIN = "cap_alerts"
_HERE = "40.25,-74.25"
_ELSEWHERE = "10.0,10.0"  # in no zone, and none within any radius the form takes
_JUST_OUTSIDE = "35.5,-74.25"  # half a degree south of the lattice's edge
_TRACKER = "device_tracker.phone"
_POINTS = "https://api.weather.gov/points"


@pytest.fixture(scope="module")
def lattice() -> ZoneSet:
    return _lattice(36.0, -80.0, 16, 24, "NY")


@pytest.fixture
def dataset(lattice, monkeypatch) -> dict[str, Any]:
    """The dataset file, stood in for. ``there`` says whether it is on disk."""
    state: dict[str, Any] = {"there": True}

    def read(_path):
        if not state["there"]:
            raise ZoneDataUnavailableError(REASON_MISSING, "nothing at the path")
        return lattice, next(iter(nws_zone_data.KNOWN_ZONE_DATA))

    monkeypatch.setattr(nws_zone_data, "read_verified", read)
    return state


@pytest.fixture(autouse=True)
def no_setup():
    """The flow is under test, not the entry it makes."""
    with patch("custom_components.cap_alerts.async_setup_entry", return_value=True):
        yield


async def _to(hass, *steps: str):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "user"}
    )
    for step in steps:
        result = await _pick(hass, result, step)
    return result


async def _pick(hass, result, step: str):
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": step}
    )


async def _give(hass, result, user_input: dict[str, Any]):
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


def _default(result, key: str) -> Any:
    marker = next(k for k in result["data_schema"].schema if str(k) == key)
    return marker.default() if callable(marker.default) else marker.default


def _entry(hass, data: dict[str, Any], **options: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_PROVIDER: "nws", **data}, options=options
    )
    entry.add_to_hass(hass)
    return entry


async def _reconfigure(hass, entry: MockConfigEntry, *steps: str):
    result = await entry.start_reconfigure_flow(hass)
    for step in steps:
        result = await _pick(hass, result, step)
    return result


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_question_follows_the_location_and_offers_the_way_back(
    hass, enable_custom_integrations
):
    result = await _to(hass, "nws", "nws_gps_loc")
    result = await _give(hass, result, {CONF_GPS_LOC: _HERE})

    assert result["type"] == "menu"
    assert result["step_id"] == "nws_lookup"
    assert result["menu_options"] == ["nws_lookup_point", "nws_lookup_region", "nws"]

    back = await _pick(hass, result, "nws")
    assert back["step_id"] == "nws"


@pytest.mark.validate_scope
@pytest.mark.asyncio
async def test_asking_about_the_region_sends_nothing_and_makes_a_local_entry(
    hass, aioclient_mock, enable_custom_integrations, dataset
):
    """The check NWS would make of the point is made against the dataset, so
    the coordinates have gone nowhere by the time the entry exists."""
    result = await _to(hass, "nws", "nws_gps_loc")
    result = await _give(hass, result, {CONF_GPS_LOC: _HERE})
    result = await _pick(hass, result, "nws_lookup_region")

    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_PROVIDER: "nws", CONF_GPS_LOC: _HERE}
    assert result["options"] == {CONF_LOCAL_ZONES: True}
    assert aioclient_mock.call_count == 0
    # The form let go of the dataset it read.
    assert async_get_zone_data(hass).loaded is False


@pytest.mark.validate_scope
@pytest.mark.asyncio
async def test_asking_about_the_location_checks_the_point_with_nws(
    hass, aioclient_mock, enable_custom_integrations, dataset
):
    aioclient_mock.get(f"{_POINTS}/40.25,-74.25", text="{}")
    result = await _to(hass, "nws", "nws_gps_loc")
    result = await _give(hass, result, {CONF_GPS_LOC: _HERE})
    assert aioclient_mock.call_count == 0

    result = await _pick(hass, result, "nws_lookup_point")

    assert result["type"] == "create_entry"
    assert result["options"] == {}
    assert aioclient_mock.call_count == 1


@pytest.mark.asyncio
async def test_a_position_in_no_zone_goes_back_to_the_form_with_what_was_typed(
    hass, enable_custom_integrations, dataset
):
    """A menu has nowhere to show an error. The form it came from does, and
    it shows the error once."""
    result = await _to(hass, "nws", "nws_gps_loc")
    result = await _give(hass, result, {CONF_GPS_LOC: _ELSEWHERE})
    result = await _pick(hass, result, "nws_lookup_region")

    assert result["type"] == "form"
    assert result["step_id"] == "nws_gps_loc"
    assert result["errors"] == {"base": "point_not_served"}
    assert _default(result, CONF_GPS_LOC) == _ELSEWHERE
    assert not hass.config_entries.async_entries(DOMAIN)

    result = await _give(hass, result, {CONF_GPS_LOC: _HERE})
    assert result["type"] == "menu"
    result = await _pick(hass, result, "nws_lookup_region")
    assert result["type"] == "create_entry"


@pytest.mark.asyncio
async def test_without_the_dataset_the_region_is_refused_and_nothing_is_made(
    hass, enable_custom_integrations, dataset
):
    """Local mode never falls back to asking by position, so an entry made
    without the dataset would fail every poll."""
    dataset["there"] = False
    result = await _to(hass, "nws", "nws_gps_loc")
    result = await _give(hass, result, {CONF_GPS_LOC: _HERE})
    result = await _pick(hass, result, "nws_lookup_region")

    assert result["step_id"] == "nws_gps_loc"
    assert result["errors"] == {"base": "zone_data_unavailable"}
    assert not hass.config_entries.async_entries(DOMAIN)

    # The other answer is still there to take.
    result = await _give(hass, result, {CONF_GPS_LOC: _HERE})
    result = await _pick(hass, result, "nws_lookup_point")
    assert result["type"] == "create_entry"


@pytest.mark.asyncio
async def test_a_tracker_is_asked_too_and_has_no_position_to_check(
    hass, enable_custom_integrations, dataset
):
    result = await _to(hass, "nws", "nws_gps_tracker")
    result = await _give(hass, result, {CONF_TRACKER_ENTITY: _TRACKER})
    assert result["step_id"] == "nws_lookup"

    result = await _pick(hass, result, "nws_lookup_region")

    assert result["type"] == "create_entry"
    assert result["data"] == {CONF_PROVIDER: "nws", CONF_TRACKER_ENTITY: _TRACKER}
    assert result["options"] == {CONF_LOCAL_ZONES: True}


@pytest.mark.asyncio
async def test_a_tracker_without_the_dataset_goes_back_to_its_own_form(
    hass, enable_custom_integrations, dataset
):
    dataset["there"] = False
    result = await _to(hass, "nws", "nws_gps_tracker")
    result = await _give(hass, result, {CONF_TRACKER_ENTITY: _TRACKER})
    result = await _pick(hass, result, "nws_lookup_region")

    assert result["step_id"] == "nws_gps_tracker"
    assert result["errors"] == {"base": "zone_data_unavailable"}
    assert _default(result, CONF_TRACKER_ENTITY) == _TRACKER


# ---------------------------------------------------------------------------
# Reconfigure
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_reconfigure_asks_again_and_keeps_the_other_options(
    hass, enable_custom_integrations, dataset
):
    entry = _entry(hass, {CONF_GPS_LOC: "41.0,-75.0"}, scan_interval=600)
    result = await _reconfigure(
        hass, entry, "reconfigure_nws", "reconfigure_nws_gps_loc"
    )
    result = await _give(hass, result, {CONF_GPS_LOC: _HERE})
    assert result["step_id"] == "reconfigure_nws_lookup"
    assert result["menu_options"] == [
        "reconfigure_nws_lookup_point",
        "reconfigure_nws_lookup_region",
        "reconfigure_nws",
    ]

    result = await _pick(hass, result, "reconfigure_nws_lookup_region")

    assert result["type"] == "abort"
    assert entry.data == {CONF_PROVIDER: "nws", CONF_GPS_LOC: _HERE}
    assert entry.options == {"scan_interval": 600, CONF_LOCAL_ZONES: True}


@pytest.mark.asyncio
async def test_reconfigure_back_to_the_location_turns_the_region_off(
    hass, enable_custom_integrations, dataset
):
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True, radius_km=50.0)
    result = await _reconfigure(
        hass, entry, "reconfigure_nws", "reconfigure_nws_gps_loc"
    )
    result = await _give(hass, result, {CONF_GPS_LOC: _HERE})
    result = await _pick(hass, result, "reconfigure_nws_lookup_point")

    assert result["type"] == "abort"
    # The distance stays for the day the region is asked about again.
    assert entry.options == {CONF_RADIUS_KM: 50.0}


@pytest.mark.parametrize(("radius_km", "served"), [(0.0, False), (100.0, True)])
@pytest.mark.asyncio
async def test_reconfigure_checks_a_position_at_the_distance_in_force(
    hass, enable_custom_integrations, dataset, radius_km, served
):
    """Outside every zone an entry can still have alerts, if a zone is within
    its distance."""
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True, radius_km=radius_km)
    result = await _reconfigure(
        hass, entry, "reconfigure_nws", "reconfigure_nws_gps_loc"
    )
    result = await _give(hass, result, {CONF_GPS_LOC: _JUST_OUTSIDE})
    result = await _pick(hass, result, "reconfigure_nws_lookup_region")

    if served:
        assert result["type"] == "abort"
        assert entry.data[CONF_GPS_LOC] == _JUST_OUTSIDE
    else:
        assert result["step_id"] == "reconfigure_nws_gps_loc"
        assert result["errors"] == {"base": "point_not_served"}
        assert _default(result, CONF_GPS_LOC) == _JUST_OUTSIDE
        assert entry.data[CONF_GPS_LOC] == _HERE


@pytest.mark.asyncio
async def test_reconfigure_a_tracker_without_the_dataset_changes_nothing(
    hass, enable_custom_integrations, dataset
):
    dataset["there"] = False
    entry = _entry(hass, {CONF_TRACKER_ENTITY: _TRACKER})
    result = await _reconfigure(
        hass, entry, "reconfigure_nws", "reconfigure_nws_gps_tracker"
    )
    result = await _give(hass, result, {CONF_TRACKER_ENTITY: "device_tracker.tablet"})
    result = await _pick(hass, result, "reconfigure_nws_lookup_region")

    assert result["step_id"] == "reconfigure_nws_gps_tracker"
    assert result["errors"] == {"base": "zone_data_unavailable"}
    assert _default(result, CONF_TRACKER_ENTITY) == "device_tracker.tablet"
    assert entry.data[CONF_TRACKER_ENTITY] == _TRACKER
    assert entry.options == {}


# ---------------------------------------------------------------------------
# Options
# ---------------------------------------------------------------------------

_SHARED = {"scan_interval": 300, "timeout": 30}


async def _options(hass, entry: MockConfigEntry):
    return await hass.config_entries.options.async_init(entry.entry_id)


async def _save(hass, entry: MockConfigEntry, **fields: Any):
    result = await _options(hass, entry)
    return await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={**_SHARED, **fields}
    )


def _fields(result) -> set[str]:
    return {str(key) for key in result["data_schema"].schema}


_LOOKUP_FIELDS = {
    CONF_LOCAL_ZONES,
    CONF_RADIUS,
    CONF_HYSTERESIS_PCT,
    CONF_REMEMBER_LOCKS,
}


@pytest.mark.parametrize(
    ("data", "shown"),
    [
        ({CONF_GPS_LOC: _HERE}, {CONF_LOCAL_ZONES, CONF_RADIUS}),
        ({CONF_TRACKER_ENTITY: _TRACKER}, _LOOKUP_FIELDS),
        ({CONF_ZONE_ID: "OHZ049"}, set()),
    ],
    ids=["fixed", "tracker", "zone"],
)
@pytest.mark.asyncio
async def test_the_lookup_fields_go_to_the_entries_they_apply_to(
    hass, enable_custom_integrations, data, shown
):
    """A fixed location does not move, so it has no hysteresis and nothing to
    remember. An entry configured by zone already asks by zone."""
    result = await _options(hass, _entry(hass, data))

    assert _fields(result) & _LOOKUP_FIELDS == shown


@pytest.mark.asyncio
async def test_an_entry_by_zone_saves_its_options_as_before(
    hass, enable_custom_integrations
):
    result = await _save(hass, _entry(hass, {CONF_ZONE_ID: "OHZ049"}))

    assert result["type"] == "create_entry"
    assert CONF_RADIUS_KM not in result["data"]


@pytest.mark.asyncio
async def test_the_distance_is_stored_in_kilometres_and_the_form_s_field_is_not(
    hass, enable_custom_integrations, dataset
):
    entry = _entry(hass, {CONF_TRACKER_ENTITY: _TRACKER}, local_zones=True)

    result = await _save(
        hass,
        entry,
        local_zones=True,
        radius=50,
        hysteresis_pct=25,
        remember_locks=False,
    )

    assert result["type"] == "create_entry"
    assert result["data"][CONF_RADIUS_KM] == 50.0
    assert CONF_RADIUS not in result["data"]
    assert result["data"][CONF_HYSTERESIS_PCT] == 25
    assert result["data"][CONF_REMEMBER_LOCKS] is False


@pytest.mark.asyncio
async def test_an_instance_set_to_miles_is_shown_and_asked_in_miles(
    hass, enable_custom_integrations, dataset
):
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True, radius_km=100.0)

    result = await _options(hass, entry)
    assert _default(result, CONF_RADIUS) == 62.1

    result = await _save(hass, entry, local_zones=True, radius=10)
    assert result["data"][CONF_RADIUS_KM] == pytest.approx(16.093, abs=0.001)


@pytest.mark.parametrize("stored", ["wide", True, float("nan"), None])
@pytest.mark.asyncio
async def test_a_stored_distance_that_is_not_a_number_shows_as_the_default(
    hass, enable_custom_integrations, stored
):
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, radius_km=stored)

    assert _default(await _options(hass, entry), CONF_RADIUS) == 0.0


@pytest.mark.asyncio
async def test_a_distance_past_the_ceiling_is_refused(
    hass, enable_custom_integrations, dataset
):
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True)

    result = await _save(hass, entry, local_zones=True, radius=401)

    assert result["type"] == "form"
    assert result["errors"] == {"base": "radius_too_wide"}
    assert entry.options == {CONF_LOCAL_ZONES: True}


@pytest.mark.parametrize("radius", [-1, True, "far", float("nan"), float("inf")])
@pytest.mark.asyncio
async def test_a_distance_that_is_not_one_is_refused(hass, radius):
    """The number field refuses most of these itself. The check does not
    depend on it."""
    entry = _entry(hass, {CONF_GPS_LOC: _HERE})

    error = await nws_flow.async_validate_options(hass, entry, {CONF_RADIUS: radius})

    assert error == "invalid_radius"


@pytest.mark.asyncio
async def test_a_wide_distance_is_asked_about_before_it_is_saved(
    hass, enable_custom_integrations, dataset
):
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True)

    result = await _save(hass, entry, local_zones=True, radius=250)

    assert result["type"] == "menu"
    assert result["step_id"] == "nws_wide_radius"
    assert result["menu_options"] == ["nws_wide_radius_keep", "init"]
    assert result["description_placeholders"] == {"radius": "250 km", "usual": "200 km"}
    assert entry.options == {CONF_LOCAL_ZONES: True}

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "nws_wide_radius_keep"}
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_RADIUS_KM] == 250.0
    assert result["data"][CONF_LOCAL_ZONES] is True
    assert CONF_RADIUS not in result["data"]


@pytest.mark.asyncio
async def test_going_back_from_a_wide_distance_saves_nothing(
    hass, enable_custom_integrations, dataset
):
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True)
    result = await _save(hass, entry, local_zones=True, radius=250)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "init"}
    )

    assert result["type"] == "form"
    assert result["step_id"] == "init"
    assert entry.options == {CONF_LOCAL_ZONES: True}


@pytest.mark.asyncio
async def test_going_back_from_a_wide_distance_shows_what_was_entered(
    hass, enable_custom_integrations, dataset
):
    """Every field of the submission, not only the distance (#527 review)."""
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True)
    result = await _save(hass, entry, local_zones=True, radius=250, scan_interval=900)

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "init"}
    )

    suggested = {
        str(key): (key.description or {}).get("suggested_value")
        for key in result["data_schema"].schema
    }
    assert suggested[CONF_RADIUS] == 250
    assert suggested["scan_interval"] == 900

    result = await hass.config_entries.options.async_configure(
        result["flow_id"], user_input={**_SHARED, "local_zones": True, "radius": 150}
    )
    assert result["type"] == "create_entry"
    assert result["data"][CONF_RADIUS_KM] == 150.0


@pytest.mark.asyncio
async def test_the_widest_distance_the_form_names_in_miles_is_accepted(
    hass, enable_custom_integrations, dataset
):
    """249 mi is 400.7 km, past the ceiling the text gave it as (#527 review)."""
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True)

    assert (
        await nws_flow.async_validate_options(hass, entry, {CONF_RADIUS: 248}) is None
    )
    assert (
        await nws_flow.async_validate_options(hass, entry, {CONF_RADIUS: 249})
        == "radius_too_wide"
    )
    strings = json.loads(
        (Path(nws_flow.__file__).parents[1] / "strings.json").read_text()
    )
    assert "(248 mi)" in strings["options"]["error"]["radius_too_wide"]


@pytest.mark.asyncio
async def test_a_wide_distance_already_in_force_is_not_asked_about_again(
    hass, enable_custom_integrations, dataset
):
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True, radius_km=250.0)

    result = await _save(hass, entry, local_zones=True, radius=250)

    assert result["type"] == "create_entry"


@pytest.mark.asyncio
async def test_the_wide_distance_step_speaks_in_miles_where_the_instance_does(
    hass, enable_custom_integrations, dataset
):
    hass.config.units = US_CUSTOMARY_SYSTEM
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True)

    result = await _save(hass, entry, local_zones=True, radius=150)

    assert result["step_id"] == "nws_wide_radius"
    assert result["description_placeholders"] == {
        "radius": "150 mi",
        "usual": "124.3 mi",
    }


@pytest.mark.asyncio
async def test_turning_the_region_on_needs_the_dataset(
    hass, enable_custom_integrations, dataset
):
    dataset["there"] = False
    entry = _entry(hass, {CONF_TRACKER_ENTITY: _TRACKER})

    result = await _save(hass, entry, local_zones=True, radius=0)
    assert result["type"] == "form"
    assert result["errors"] == {"base": "zone_data_unavailable"}
    assert entry.options == {}

    dataset["there"] = True
    result = await _save(hass, entry, local_zones=True, radius=0)
    assert result["type"] == "create_entry"
    assert result["data"][CONF_LOCAL_ZONES] is True


@pytest.mark.asyncio
async def test_turning_the_region_on_checks_a_fixed_position_at_the_new_distance(
    hass, enable_custom_integrations, dataset
):
    entry = _entry(hass, {CONF_GPS_LOC: _JUST_OUTSIDE})

    result = await _save(hass, entry, local_zones=True, radius=0)
    assert result["errors"] == {"base": "point_not_served"}

    result = await _save(hass, entry, local_zones=True, radius=100)
    assert result["type"] == "create_entry"


@pytest.mark.asyncio
async def test_an_entry_already_asking_by_region_is_not_locked_out_of_its_options(
    hass, enable_custom_integrations, dataset
):
    """The form submits every field. Checking a switch that did not change
    would keep an entry whose dataset has gone from changing anything else,
    turning the region off included."""
    dataset["there"] = False
    entry = _entry(hass, {CONF_GPS_LOC: _HERE}, local_zones=True)

    result = await _save(hass, entry, local_zones=True, radius=20)

    assert result["type"] == "create_entry"
    assert result["data"][CONF_RADIUS_KM] == 20.0


# ---------------------------------------------------------------------------
# The check itself
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("gps", "error"),
    [("not a position", "invalid_gps"), ("95.0,-74.25", "invalid_gps")],
)
@pytest.mark.asyncio
async def test_a_position_that_cannot_be_read_is_not_a_place(hass, dataset, gps, error):
    data = {CONF_PROVIDER: "nws", CONF_GPS_LOC: gps}

    assert await async_local_scope_error(hass, data) == error
    assert async_get_zone_data(hass).loaded is False
