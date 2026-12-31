"""An NWS entry in local mode inside Home Assistant: set up, restarted, unloaded, removed (#316).

``providers/nws_local.py`` is what connects the three parts built before it:
the provider's local-mode poll (``nws.py``), the shared zone dataset
(``nws_zone_data.py``) and the entry's lock records on disk
(``nws_lock_data.py``). These tests set a real config entry up in a test
instance, with the service and the dataset file stood in for, and hold the
whole to what the parts promise separately:

* nothing is sent by point, at setup or on any poll;
* a restart asks NWS exactly what was asked before it, because the lock
  record was written down and is taken up again;
* without the dataset the entry fails and sends nothing;
* unloading writes the records and lets go of the dataset; removing the last
  entry in local mode keeps the records 90 days, marked with the day, and an
  entry added again within it takes them up.
"""

from __future__ import annotations

import itertools
import json
import random
import threading
from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.cap_alerts import diagnostics
from custom_components.cap_alerts.providers import (
    ProviderError,
    nws_offset,
    nws_zone_data,
)
from custom_components.cap_alerts.providers.nws import NWSProvider
from custom_components.cap_alerts.providers.nws_local import (
    NWSLocalHost,
    async_fixed_points,
    local_mode,
)
from custom_components.cap_alerts.providers.nws_lock_data import (
    LOCK_KEEP_DAYS,
    LOCK_SAVE_DELAY,
    LockRecordFile,
)
from custom_components.cap_alerts.providers.nws_offset import LockStore, grid_point
from custom_components.cap_alerts.providers.nws_zone_data import (
    REASON_MISSING,
    ZoneDataUnavailableError,
    async_get_zone_data,
    zone_data_path,
)
from custom_components.cap_alerts.providers.nws_zones import ZoneSet
from tests.ha_testing import (
    MockConfigEntry,
    async_fire_time_changed,
)
from tests.test_nws_local import (
    _HOME,
    _NWS,
    _alert,
    _everywhere,
    _number,
    _statement,
)
from tests.test_nws_lock_data import real_storage
from tests.test_nws_matching import _lattice

DOMAIN = "cap_alerts"
_DATA = {"provider": "nws", "gps_loc": "40.25,-74.25"}
_OPTIONS = {"local_zones": True, "radius_km": 100.0}


@pytest.fixture(scope="module")
def lattice() -> ZoneSet:
    return _lattice(36.0, -80.0, 16, 24, "NY")


@pytest.fixture
def storage(hass, tmp_path, enable_custom_integrations):
    # The home set in Home Assistant is where the entry is, as in most
    # installations, so the record seeded on it is the entry's own.
    hass.config.latitude, hass.config.longitude = 40.25, -74.25
    with real_storage(hass, tmp_path) as directory:
        yield directory


@pytest.fixture
def dataset(lattice, monkeypatch) -> dict[str, Any]:
    """The dataset file, stood in for. ``there`` says whether it is on disk."""
    state: dict[str, Any] = {"there": True, "reads": 0}

    def read(_path):
        state["reads"] += 1
        if not state["there"]:
            raise ZoneDataUnavailableError(REASON_MISSING, "nothing at the path")
        return lattice, next(iter(nws_zone_data.KNOWN_ZONE_DATA))

    monkeypatch.setattr(nws_zone_data, "read_verified", read)
    return state


@pytest.fixture
def service(monkeypatch) -> _NWS:
    """The NWS service, for every provider the instance makes."""
    stand_in = _NWS(_everywhere())

    async def page(_provider, session, url, *, user_agent=None):
        return await stand_in(session, url, user_agent=user_agent)

    monkeypatch.setattr(NWSProvider, "_fetch_page", page)
    return stand_in


def _entry(hass: HomeAssistant, **options: Any) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=dict(_DATA),
        options={**_OPTIONS, **options},
        unique_id="nws-local-test",
    )
    entry.add_to_hass(hass)
    return entry


async def _set_up(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def _lock_file(storage, entry: MockConfigEntry):
    return storage / "cap_alerts.nws_locks"


async def _after_the_save_delay(hass: HomeAssistant) -> None:
    async_fire_time_changed(
        hass, dt_util.utcnow() + timedelta(seconds=LOCK_SAVE_DELAY + 1)
    )
    await hass.async_block_till_done()


# ---------------------------------------------------------------------------
# Which entries run in local mode
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("data", "options", "expected"),
    [
        # A fixed location runs in local mode and asks for nothing to be
        # remembered: it has no such option, and its own record is always kept.
        ({"provider": "nws", "gps_loc": "1,2"}, {"local_zones": True}, (True, False)),
        (
            {"provider": "nws", "tracker_entity": "device_tracker.x"},
            {"local_zones": True},
            (True, True),
        ),
        (
            {"provider": "nws", "tracker_entity": "device_tracker.x"},
            {"local_zones": True, "remember_locks": False},
            (True, False),
        ),
        ({"provider": "nws", "gps_loc": "1,2"}, {}, (False, False)),
        ({"provider": "nws", "gps_loc": "1,2"}, {"local_zones": False}, (False, False)),
        (
            {"provider": "nws", "zone_id": "NYZ072"},
            {"local_zones": True},
            (False, False),
        ),
        (
            {"provider": "nws", "zone_id": "NYZ072", "gps_loc": "1,2"},
            {"local_zones": True},
            (False, False),
        ),
        ({"provider": "eccc", "gps_loc": "1,2"}, {"local_zones": True}, (False, False)),
        ({"provider": "nws"}, {"local_zones": True}, (False, False)),
    ],
)
def test_local_mode_is_for_an_nws_entry_located_by_coordinates(data, options, expected):
    assert local_mode(data, options) == expected


# ---------------------------------------------------------------------------
# A whole entry
# ---------------------------------------------------------------------------


async def test_an_entry_in_local_mode_sets_up_and_never_asks_by_point(
    hass, storage, dataset, service
):
    """Set up from nothing: the dataset is read once, on the first poll and
    not before; every request is by zone list; the alert at the position is
    there; and the lock record made is on disk after the save delay."""
    entry = _entry(hass)
    assert dataset["reads"] == 0

    await _set_up(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert dataset["reads"] == 1
    assert service.urls
    for url in service.urls:
        assert "zone=" in url
        assert "point" not in url
        assert "40.25" not in url
    here = f"{_number(*_HOME):04d}"
    assert any(
        alert.parameters["VTEC"][0].split(".")[5] == here
        for alert in entry.runtime_data.data.values()
    )

    await _after_the_save_delay(hass)
    document = json.loads(_lock_file(storage, entry).read_text())
    assert len(document["data"]["records"]) == 1
    assert document["data"]["in_force"] == {entry.entry_id: 0}
    assert document["data"]["seeded"] == [0]  # the home, where the entry is


async def test_a_restart_asks_what_was_asked_before_it(
    hass, storage, dataset, service, monkeypatch
):
    """The point of keeping the records. Unloaded and set up again, the
    entry takes up the record it made and names the same zones. With the
    file gone the place is drawn again, with another offset: that is what
    a restart would cost without the file.

    The draws are made from known seeds here. Two draws left to chance name
    the same zones on this coarse lattice about once in 150 times, and a
    test must not depend on that.
    """
    seeds = itertools.count(1)
    monkeypatch.setattr(
        nws_offset,
        "secrets",
        SimpleNamespace(SystemRandom=lambda: random.Random(next(seeds))),
    )

    def record() -> list[float]:
        document = json.loads(_lock_file(storage, entry).read_text())
        assert len(document["data"]["records"]) == 1
        return document["data"]["records"][0]

    entry = _entry(hass)
    await _set_up(hass, entry)
    first = service.shape()[0]

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    drawn = record()  # written at unload, no delay
    service.urls.clear()
    await _set_up(hass, entry)

    assert service.shape()[0] == first
    assert record() == drawn

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    _lock_file(storage, entry).unlink()
    await _set_up(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    again = record()
    assert again[:2] == drawn[:2]  # the same place
    assert again[3:5] != drawn[3:5]  # through another offset and bearing


async def test_without_the_dataset_the_entry_is_not_ready_and_nothing_is_sent(
    hass, storage, dataset, service
):
    """It never falls back to asking by point. The reason is kept for
    diagnostics and names no position."""
    dataset["there"] = False
    entry = _entry(hass)

    assert not await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert service.urls == []
    assert not async_get_zone_data(hass).loaded

    # The file is put in place; the next attempt finds it.
    dataset["there"] = True
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert service.urls


async def test_an_entry_started_out_of_coverage_loads_with_no_alerts(
    hass, storage, dataset, service
):
    """Home Assistant restarted while the tracker is abroad. By point the
    entry would wait in setup retry until the tracker came back."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"provider": "nws", "gps_loc": "10.0,-30.0"},
        options=dict(_OPTIONS),
        unique_id="nws-local-abroad",
    )
    entry.add_to_hass(hass)

    await _set_up(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert not entry.runtime_data.data
    assert service.urls == []


def _stored(storage) -> dict[str, Any]:
    return json.loads((storage / "cap_alerts.nws_locks").read_text())["data"]


def _today() -> int:
    return dt_util.utcnow().toordinal()


async def test_unloading_lets_go_of_the_dataset_and_removing_marks_the_records(
    hass, storage, dataset, service
):
    entry = _entry(hass)
    await _set_up(hass, entry)
    assert async_get_zone_data(hass).loaded

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    assert not async_get_zone_data(hass).loaded
    kept = _stored(storage)["records"]
    assert "retired_on" not in _stored(storage)

    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()

    stored = _stored(storage)
    assert stored["records"] == kept
    assert stored["in_force"] == {}
    assert stored["retired_on"] == _today()
    assert entry.entry_id not in hass.data[DOMAIN]["nws_local"]
    # No write scheduled before the removal takes the mark off after it.
    await _after_the_save_delay(hass)
    assert _stored(storage)["retired_on"] == _today()


async def test_two_entries_share_one_dataset_and_one_file_of_records(
    hass, storage, dataset, service
):
    """Two fixed locations 200 km apart. Each is a fixed point, so each has a
    record seeded on it, and both are in the one file with the entry that is
    on each."""
    first = _entry(hass)
    second = MockConfigEntry(
        domain=DOMAIN,
        data={"provider": "nws", "gps_loc": "41.75,-72.75"},
        options=dict(_OPTIONS),
        unique_id="nws-local-test-2",
    )
    second.add_to_hass(hass)

    await _set_up(hass, first)  # setting the integration up loads both
    assert second.state is ConfigEntryState.LOADED
    await _after_the_save_delay(hass)  # both polls asked; it is written once

    assert dataset["reads"] == 1
    kept = sorted(path.name for path in storage.iterdir() if "nws_locks" in path.name)
    assert kept == ["cap_alerts.nws_locks"], sorted(p.name for p in storage.iterdir())
    stored = json.loads(_lock_file(storage, first).read_text())["data"]
    assert [row[:2] for row in stored["records"]] == [
        list(grid_point(40.25, -74.25)),
        list(grid_point(41.75, -72.75)),
    ]
    assert stored["in_force"] == {first.entry_id: 0, second.entry_id: 1}
    assert stored["seeded"] == [0, 1]

    assert await hass.config_entries.async_unload(first.entry_id)
    await hass.async_block_till_done()
    assert async_get_zone_data(hass).loaded  # the second entry still holds it
    assert await hass.config_entries.async_unload(second.entry_id)
    await hass.async_block_till_done()
    assert not async_get_zone_data(hass).loaded


async def test_an_entry_removed_gives_up_its_record_and_the_last_marks_the_file(
    hass, storage, dataset, service
):
    first = _entry(hass)
    second = MockConfigEntry(
        domain=DOMAIN,
        data={"provider": "nws", "gps_loc": "41.75,-72.75"},
        options=dict(_OPTIONS),
        unique_id="nws-local-test-2",
    )
    second.add_to_hass(hass)
    await _set_up(hass, first)
    await _after_the_save_delay(hass)

    await hass.config_entries.async_remove(second.entry_id)
    await hass.async_block_till_done()

    stored = json.loads(_lock_file(storage, first).read_text())["data"]
    assert stored["in_force"] == {first.entry_id: 0}
    assert len(stored["records"]) == 2  # remembered: the place is not drawn again

    assert "retired_on" not in stored

    await hass.config_entries.async_remove(first.entry_id)
    await hass.async_block_till_done()
    stored = _stored(storage)
    assert stored["in_force"] == {}
    assert len(stored["records"]) == 2
    assert stored["retired_on"] == _today()
    await _after_the_save_delay(hass)
    assert _stored(storage)["retired_on"] == _today()


async def test_the_fixed_points_are_the_home_the_fixed_entries_and_the_zones(
    hass, storage
):
    """All of it is what Home Assistant already holds. A tracker entry has no
    fixed place, an entry that sends its coordinates is not in local mode,
    and a zone with nothing usable for a position is passed over."""
    hass.config.latitude, hass.config.longitude = 40.7033, -74.017
    _entry(hass)  # fixed, in local mode, at 40.25,-74.25
    for unique, data, options in (
        (
            "tracker",
            {
                "provider": "nws",
                "tracker_entity": "device_tracker.x",
                "gps_loc": "41.0,-73.0",
            },
            _OPTIONS,
        ),
        ("by-point", {"provider": "nws", "gps_loc": "42.0,-72.0"}, {}),
        ("by-zone", {"provider": "nws", "zone_id": "NYZ072"}, _OPTIONS),
    ):
        MockConfigEntry(
            domain=DOMAIN, data=data, options=dict(options), unique_id=unique
        ).add_to_hass(hass)
    hass.states.async_set(
        "zone.work", "0", {"latitude": 40.9, "longitude": -73.8, "radius": 100}
    )
    hass.states.async_set("zone.cabin", "0", {"latitude": 43.1, "longitude": -74.5})
    hass.states.async_set("zone.home", "0", {"latitude": 40.7033, "longitude": -74.017})
    hass.states.async_set("zone.broken", "0", {"latitude": "40.1", "longitude": None})
    hass.states.async_set("zone.flag", "0", {"latitude": True, "longitude": 1.0})
    hass.states.async_set("zone.bare", "0", {})

    assert async_fixed_points(hass) == [
        (40.7033, -74.017),  # the home, first, and not again as zone.home
        (40.25, -74.25),  # the fixed entry in local mode
        (43.1, -74.5),  # zone.cabin
        (40.9, -73.8),  # zone.work
    ]

    hass.config.latitude, hass.config.longitude = 0.0, 0.0  # never set
    assert async_fixed_points(hass)[0] == (40.25, -74.25)


async def test_every_entry_in_local_mode_is_claimed_when_the_first_is_set_up(
    hass, storage, dataset, service
):
    """A record drawn by whichever entry polls first has to suit them all,
    so each one's radius is known before any has polled. The wide entry here
    is disabled and never polls at all; it still counts, because it uses the
    records when it comes back."""
    wide = MockConfigEntry(
        domain=DOMAIN,
        data={"provider": "nws", "gps_loc": "40.26,-74.26"},
        options={"local_zones": True, "radius_km": 400.0},
        unique_id="nws-local-wide",
        disabled_by=ConfigEntryDisabler.USER,
    )
    wide.add_to_hass(hass)
    narrow = _entry(hass, radius_km=0.0)
    await _set_up(hass, narrow)
    await _after_the_save_delay(hass)

    stored = json.loads(_lock_file(storage, narrow).read_text())["data"]
    assert len(stored["records"]) == 1
    assert stored["records"][0][5] == 140.0  # the range a 400 km radius draws from
    assert stored["in_force"] == {narrow.entry_id: 0}


async def test_with_the_option_off_nothing_of_local_mode_is_touched(
    hass, storage, dataset, monkeypatch
):
    """An entry that asks by point reads no dataset and writes no lock
    records, and its provider is given nothing."""
    asked: list[str] = []

    async def page(_provider, _session, url, *, user_agent=None):
        asked.append(url)
        return {"type": "FeatureCollection", "features": []}

    monkeypatch.setattr(NWSProvider, "_fetch_page", page)
    entry = _entry(hass, local_zones=False)

    await _set_up(hass, entry)
    await _after_the_save_delay(hass)

    assert asked and all("point=40.25,-74.25" in url for url in asked)
    assert dataset["reads"] == 0
    assert entry.runtime_data.provider.local is None
    assert not _lock_file(storage, entry).exists()


async def test_with_remembering_off_the_entry_keeps_only_the_record_in_force(
    hass, storage, dataset, service
):
    """The entry's setting reaches its file: three records were kept, the
    setting is switched off, and the next setup leaves the one in force."""
    entry = _entry(hass, remember_locks=False)
    locks = LockStore()
    for place in ((36.5, -79.0), (43.0, -70.0), _HOME):
        locks.lock_for(*place, radius_km=100.0, hysteresis_pct=0.0, today=1)
    await LockRecordFile(hass).async_save_now(locks)
    kept = json.loads(_lock_file(storage, entry).read_text())["data"]["records"]
    assert len(kept) == 3

    await _set_up(hass, entry)
    await _after_the_save_delay(hass)

    after = json.loads(_lock_file(storage, entry).read_text())["data"]["records"]
    assert [record[:6] for record in after] == [kept[2][:6]]


async def test_a_damaged_lock_file_does_not_stop_the_entry(
    hass, storage, dataset, service, caplog
):
    """The records that can be read are used, the file is made whole, and
    the entry sets up."""
    entry = _entry(hass)
    await _set_up(hass, entry)
    first = service.shape()[0]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    file = _lock_file(storage, entry)
    whole = file.read_bytes()
    file.write_bytes(whole[: whole.rindex(b"]") - 1] + b"\xff\x00 and then nothing")

    service.urls.clear()
    await _set_up(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert service.shape()[0] == first  # the record survived the damage
    assert "1 record(s) recovered" in caplog.text
    assert len(json.loads(file.read_text())["data"]["records"]) == 1


# ---------------------------------------------------------------------------
# The zone data file goes with the last entry that uses it
# ---------------------------------------------------------------------------


def _zone_file(hass: HomeAssistant, storage):
    """A file at the dataset's fixed path. Reading it is stood in for by the
    ``dataset`` fixture, so what it holds does not matter here."""
    path = zone_data_path(hass)
    assert path.parent == storage
    path.write_bytes(b"the zone data")
    return path


_BY_ZONE = {"provider": "nws", "zone_id": "NYZ005"}


def _other_entry(
    hass: HomeAssistant,
    unique_id: str,
    data: dict[str, Any] | None = None,
    **options: Any,
) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN, data=dict(data or _DATA), options=options, unique_id=unique_id
    )
    entry.add_to_hass(hass)
    return entry


async def _set_up_all(hass: HomeAssistant, *entries: MockConfigEntry) -> None:
    """Setting up one entry of an integration sets up the rest with it."""
    assert await hass.config_entries.async_setup(entries[0].entry_id)
    await hass.async_block_till_done()
    assert all(entry.state is ConfigEntryState.LOADED for entry in entries)


async def _remove(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()


async def test_the_zone_data_goes_with_the_last_local_mode_entry(
    hass, storage, dataset, service
):
    file = _zone_file(hass, storage)
    first = _entry(hass)
    second = _other_entry(hass, "nws-local-second", **_OPTIONS)
    by_zone = _other_entry(hass, "nws-by-zone", _BY_ZONE)
    await _set_up_all(hass, first, second, by_zone)

    await _remove(hass, first)
    assert file.exists()  # the second still uses it

    await _remove(hass, second)
    assert not file.exists()
    # The entry configured by zone is untouched.
    assert by_zone.state is ConfigEntryState.LOADED


async def test_an_entry_that_never_used_it_does_not_take_the_zone_data_with_it(
    hass, storage, dataset, service
):
    """The file was put there ahead of turning local mode on. Deleting some
    other entry leaves it, while any entry remains."""
    file = _zone_file(hass, storage)
    by_zone = _other_entry(hass, "nws-by-zone", _BY_ZONE)
    another = _other_entry(hass, "nws-by-zone-too", {**_BY_ZONE, "zone_id": "NYZ006"})
    await _set_up_all(hass, by_zone, another)

    await _remove(hass, by_zone)

    assert file.exists()


async def test_the_zone_data_goes_with_the_integration_s_last_entry(
    hass, storage, dataset, service
):
    """Whatever that entry was: nothing is left behind when the integration is."""
    file = _zone_file(hass, storage)
    by_zone = _other_entry(hass, "nws-by-zone", _BY_ZONE)
    await _set_up_all(hass, by_zone)

    await _remove(hass, by_zone)

    assert not file.exists()


async def test_a_disabled_local_mode_entry_keeps_the_zone_data(
    hass, storage, dataset, service
):
    """It needs the file when it is enabled again."""
    file = _zone_file(hass, storage)
    first = _entry(hass)
    disabled = MockConfigEntry(
        domain=DOMAIN,
        data=dict(_DATA),
        options=dict(_OPTIONS),
        unique_id="nws-local-disabled",
        disabled_by=ConfigEntryDisabler.USER,
    )
    disabled.add_to_hass(hass)
    await _set_up(hass, first)

    await _remove(hass, first)

    assert file.exists()


async def test_turning_local_mode_off_keeps_the_zone_data(
    hass, storage, dataset, service
):
    """It may be turned on again. Only deleting the entry removes the file."""
    file = _zone_file(hass, storage)
    entry = _entry(hass)
    await _set_up(hass, entry)

    hass.config_entries.async_update_entry(entry, options={"local_zones": False})
    await hass.async_block_till_done()
    assert file.exists()

    await _remove(hass, entry)
    assert not file.exists()  # the integration's last entry


async def test_an_entry_is_removed_even_if_the_zone_data_cannot_be(
    hass, storage, dataset, service, caplog
):
    path = zone_data_path(hass)
    path.mkdir()
    entry = _entry(hass)
    await _set_up(hass, entry)

    await _remove(hass, entry)

    assert hass.config_entries.async_get_entry(entry.entry_id) is None
    assert path.is_dir()
    assert "could not be removed" in caplog.text
    assert _stored(storage)["retired_on"] == _today()


# ---------------------------------------------------------------------------
# What the entry shows: three counts, and a distance on each alert (#430)
# ---------------------------------------------------------------------------


def _count(hass: HomeAssistant, entry: MockConfigEntry, suffix: str) -> State | None:
    """The state of one of the entry's count sensors, or ``None`` if there is none."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "sensor", DOMAIN, f"{entry.entry_id}_{suffix}"
    )
    return None if entity_id is None else hass.states.get(entity_id)


def _counts(hass: HomeAssistant, entry: MockConfigEntry) -> tuple[str, str, str]:
    """At the position, nearby, and both, as the sensors state them."""
    states = [_count(hass, entry, name) for name in _COUNTS]
    assert all(state is not None for state in states)
    return tuple(state.state for state in states)


_COUNTS = ("count", "count_nearby", "count_area")


def _incidents(hass: HomeAssistant) -> list[State]:
    return [
        state
        for state in hass.states.async_all("sensor")
        if state.attributes.get("device_class") == "incident"
    ]


async def test_an_entry_in_local_mode_counts_at_the_position_nearby_and_both(
    hass, storage, dataset, service
):
    """The count there was before keeps its meaning: the alerts that apply at
    the position. Beside it are the alerts within the radius that do not, and
    the two together. Each alert carries its distance."""
    entry = _entry(hass)

    await _set_up(hass, entry)

    here, nearby, both = map(int, _counts(hass, entry))
    assert here == 1  # the square the position is in
    assert nearby > 5
    assert both == here + nearby == len(entry.runtime_data.data)
    for name, number in zip(_COUNTS, (here, nearby, both), strict=True):
        attributes = _count(hass, entry, name).attributes
        assert (attributes["active"], attributes["upcoming"]) == (number, 0)
    assert [_count(hass, entry, name).entity_id for name in _COUNTS] == [
        "sensor.cap_alerts_nws_alert_count",
        "sensor.cap_alerts_nws_nearby_alert_count",
        "sensor.cap_alerts_nws_alert_count_within_radius",
    ]

    distances = [state.attributes["distance_km"] for state in _incidents(hass)]
    assert len(distances) == both
    assert distances.count(0.0) == 1
    # The radius, and what a square's edge may be simplified by.
    assert all(0.0 <= distance <= 102.0 for distance in distances)


async def test_the_counts_split_the_alerts_still_to_start_by_place_too(
    hass, storage, dataset, service
):
    here = _number(*_HOME)
    service.active = [_alert(1, [here]), _alert(2, [here + 1]), _alert(3, [here + 1])]
    service.active[0]["properties"]["onset"] = "2098-01-01T00:00:00+00:00"
    service.active[1]["properties"]["onset"] = "2098-01-01T00:00:00+00:00"
    entry = _entry(hass)

    await _set_up(hass, entry)

    split = [
        (state.attributes["active"], state.attributes["upcoming"])
        for state in (_count(hass, entry, name) for name in _COUNTS)
    ]
    assert split == [(0, 1), (1, 1), (1, 2)]


async def test_an_alert_that_cannot_be_placed_counts_at_the_position(
    hass, storage, dataset, service
):
    """It may be for the position. Counted as nearby, a count of zero at the
    position would say that nothing is."""
    unknown = _alert(3, [_number(*_HOME)])
    unknown["properties"]["affectedZones"] = [
        "https://api.weather.gov/zones/forecast/NYZ999"
    ]
    service.active = [unknown]
    entry = _entry(hass)

    await _set_up(hass, entry)

    assert _counts(hass, entry) == ("1", "0", "1")
    (state,) = _incidents(hass)
    assert "distance_km" not in state.attributes


async def test_a_product_without_vtec_is_counted_where_it_is(
    hass, storage, dataset, service
):
    """A Special Weather Statement for the square the position is in and one
    for a square to the east. The provider gives such products IDs of its
    own; each is still counted where it lies."""
    here = _number(*_HOME)
    service.active = [_statement(1, [here]), _statement(2, [here + 2])]
    entry = _entry(hass)

    await _set_up(hass, entry)

    assert _counts(hass, entry) == ("1", "1", "2")
    distances = sorted(state.attributes["distance_km"] for state in _incidents(hass))
    assert distances[0] == 0.0
    # Two squares east: its near edge is three quarters of a degree away.
    assert distances[1] == pytest.approx(63.7, abs=0.5)


async def test_a_tracker_on_the_move_moves_the_counts_and_the_distances(
    hass, storage, dataset, service
):
    """From one square to the next: the alert that applied is now nearby, and
    the one that was nearby applies. No alert is announced again, and the
    distance is on the state without being kept in history, where a new one
    on every poll would store the whole of each alert's text again."""
    here = _number(*_HOME)
    service.active = [_alert(1, [here]), _alert(2, [here + 1])]
    hass.states.async_set(
        "device_tracker.x", "away", {"latitude": 40.25, "longitude": -74.25}
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"provider": "nws", "tracker_entity": "device_tracker.x"},
        options=dict(_OPTIONS),
        unique_id="nws-local-tracker",
    )
    entry.add_to_hass(hass)
    await _set_up(hass, entry)

    def seen() -> dict[str, float]:
        return {
            state.attributes["parameters"]["VTEC"][0].split(".")[5]: (
                state.attributes["distance_km"]
            )
            for state in _incidents(hass)
        }

    assert _counts(hass, entry) == ("1", "1", "2")
    before = seen()
    assert before["0001"] == 0.0 and before["0002"] > 15.0
    announced: list[str] = []
    for kind in ("created", "updated", "removed"):
        hass.bus.async_listen(
            f"incident_{kind}", lambda event: announced.append(event.event_type)
        )

    hass.states.async_set(
        "device_tracker.x", "away", {"latitude": 40.25, "longitude": -73.75}
    )
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert _counts(hass, entry) == ("1", "1", "2")
    after = seen()
    assert after["0002"] == 0.0 and after["0001"] > 15.0
    assert announced == []
    for state in _incidents(hass):
        assert "distance_km" in state.state_info["unrecorded_attributes"]


async def test_a_new_alert_says_how_far_away_it_is_when_it_is_announced(
    hass, storage, dataset, service
):
    """An automation on ``incident_created`` can read the distance off the
    entity the event names, and so tell an alert here from one nearby."""
    here = _number(*_HOME)
    service.active = []
    entry = _entry(hass)
    await _set_up(hass, entry)
    told: dict[str, float | None] = {}

    @callback
    def note(event) -> None:
        state = hass.states.get(event.data["entity_id"])
        told[state.attributes["parameters"]["VTEC"][0].split(".")[5]] = (
            state.attributes.get("distance_km")
        )

    hass.bus.async_listen("incident_created", note)
    service.active = [_alert(1, [here]), _alert(2, [here + 1])]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert told["0001"] == 0.0
    assert told["0002"] == pytest.approx(21.2, abs=0.5)


async def test_after_a_restart_the_counts_wait_for_the_first_poll(
    hass, storage, dataset, service
):
    """Until it lands nothing is placed, and every alert taken up from before
    the restart would count as at the position. The sensors are unavailable
    until then, so no number stands that a poll has not placed."""
    entry = _entry(hass)
    await _set_up(hass, entry)
    before = _counts(hass, entry)
    placed: list[tuple[str, str, str]] = []

    @callback
    def note(event) -> None:
        if event.data["entity_id"] in ids and event.data["new_state"] is not None:
            placed.append((event.data["entity_id"], event.data["new_state"].state))

    ids = {_count(hass, entry, name).entity_id: name for name in _COUNTS}
    hass.bus.async_listen("state_changed", note)

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()

    assert _counts(hass, entry) == before
    want = dict(zip(ids, before, strict=True))
    assert placed
    assert all(state in ("unavailable", want[one]) for one, state in placed), placed


async def test_an_alert_that_left_the_feed_during_a_restart_keeps_its_place(
    hass, storage, dataset, service
):
    """It is held until it expires, as one that leaves the feed while Home
    Assistant runs is. Its place was worked out before the restart; without
    it, an alert two counties away would count as at the position."""
    here = _number(*_HOME)
    service.active = [_alert(1, [here]), _alert(2, [here + 1]), _alert(3, [here + 2])]
    entry = _entry(hass)
    await _set_up(hass, entry)
    before = sorted(state.attributes["distance_km"] for state in _incidents(hass))
    assert _counts(hass, entry) == ("1", "2", "3")

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()  # what the entry saves is written
    service.active = service.active[:2]
    await _set_up(hass, entry)

    for _poll in range(3):
        assert _counts(hass, entry) == ("1", "2", "3")
        held = sorted(state.attributes["distance_km"] for state in _incidents(hass))
        assert held == before
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()


async def test_an_alert_cancelled_during_a_restart_is_found_to_be(
    hass, storage, dataset, service
):
    """The lookup for cancellations asks about the alerts it knows were held,
    and after a restart it knows them from what was saved."""
    here = _number(*_HOME)
    service.active = [_alert(1, [here]), _alert(2, [here + 1])]
    entry = _entry(hass)
    await _set_up(hass, entry)

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()  # what the entry saves is written
    service.active = service.active[:1]
    service.cancel = [_alert(2, [here + 1], msg_type="Cancel")]
    await _set_up(hass, entry)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert _counts(hass, entry) == ("1", "0", "1")


async def test_an_empty_reply_moves_no_alert_to_the_position(
    hass, storage, dataset, service
):
    """Every alert held is then absent at once, and each keeps its place. Past
    a cap on how many absent alerts are remembered, the rest would lose it."""
    entry = _entry(hass, radius_km=800.0)
    await _set_up(hass, entry)
    before = _counts(hass, entry)
    assert int(before[1]) > 300

    service.active = []
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()

    assert _counts(hass, entry) == before


async def test_an_entry_that_asks_by_point_has_one_count_and_no_distances(
    hass, storage, dataset, monkeypatch
):
    here = _number(*_HOME)

    async def page(_provider, _session, _url, *, user_agent=None):
        found = [_alert(1, [here]), _alert(2, [here])]
        return {"type": "FeatureCollection", "features": found}

    monkeypatch.setattr(NWSProvider, "_fetch_page", page)
    entry = _entry(hass, local_zones=False)

    await _set_up(hass, entry)

    assert _count(hass, entry, "count").state == "2"
    assert _count(hass, entry, "count_nearby") is None
    assert _count(hass, entry, "count_area") is None
    assert len(_incidents(hass)) == 2
    assert not any("distance_km" in state.attributes for state in _incidents(hass))


async def test_switching_local_mode_off_takes_the_two_extra_counts_away(
    hass, storage, dataset, service, monkeypatch
):
    """They would otherwise stay in the registry for ever, unavailable.
    Another entry's are its own and stay."""
    entry = _entry(hass)
    await _set_up(hass, entry)
    other = _other_entry(hass, "nws-local-other", **_OPTIONS)
    await _set_up(hass, other)
    first = _count(hass, entry, "count").entity_id

    async def page(_provider, _session, _url, *, user_agent=None):
        return {"type": "FeatureCollection", "features": []}

    monkeypatch.setattr(NWSProvider, "_fetch_page", page)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "local_zones": False}
    )
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert _count(hass, entry, "count_nearby") is None
    assert _count(hass, entry, "count_area") is None
    assert _count(hass, entry, "count").entity_id == first
    assert _count(hass, other, "count_nearby") is not None
    assert _count(hass, other, "count_area") is not None


# ---------------------------------------------------------------------------
# The diagnostics download
# ---------------------------------------------------------------------------


def _leaves(payload: Any) -> tuple[list[float], str]:
    """Every number in a diagnostics payload, and every key and text in it
    but the timestamps, as one text."""
    numbers: list[float] = []
    words: list[str] = []
    waiting = [payload]
    while waiting:
        value = waiting.pop()
        if isinstance(value, dict):
            words.extend(map(str, value))
            waiting.extend(value.values())
        elif isinstance(value, (list, tuple)):
            waiting.extend(value)
        elif isinstance(value, bool) or value is None:
            continue
        elif isinstance(value, (int, float)):
            numbers.append(float(value))
        elif dt_util.parse_datetime(str(value)) is None:
            words.append(str(value))
    return numbers, "\n".join(words)


async def test_the_diagnostics_download_holds_nothing_a_place_could_be_worked_out_from(
    hass, storage, dataset, service
):
    """The download is pasted into public issues. For an entry in local mode it
    says what the mode did, in a few words, and carries no coordinate, no number
    of the lock record, no distance and no zone."""
    entry = _entry(hass)
    await _set_up(hass, entry)
    provider = entry.runtime_data.provider
    assert len(entry.runtime_data.data) > 5

    payload = await diagnostics.async_get_config_entry_diagnostics(hass, entry)

    local = payload["source"]["local_mode"]
    assert local["position"] == "in_coverage"
    assert local["zone_lists"] == len(service.asked()) > 0
    assert local["lock_records"] == 1
    assert local["alerts_in_area_asked"] is True
    assert local["alerts_placed"] == {
        "at_position": True,
        "nearby": True,
        "unplaced": False,
    }
    # Nor what names one of the public alerts it holds.
    assert all(
        alert_id not in json.dumps(payload) for alert_id in entry.runtime_data.data
    )
    known = next(iter(nws_zone_data.KNOWN_ZONE_DATA))
    assert local["zone_dataset"] == {
        "loaded": True,
        "sha256": known,
        "release_date": nws_zone_data.KNOWN_ZONE_DATA[known],
    }
    assert payload["source"]["endpoints"]
    assert all(
        url.endswith("zone=**REDACTED**") for url in payload["source"]["endpoints"]
    )

    # Timestamps are set aside first: the seconds of one can read like the
    # start of a coordinate, and this test must not depend on the clock.
    numbers, text = _leaves(payload)
    record = provider.local.locks.as_dict()["records"][0]
    secret = [abs(v) for v in (*_HOME, *record) if isinstance(v, float) and v % 1]
    assert len(secret) >= 2  # the position, and what the offset was drawn as
    # A whole number in the download is a count or a setting.
    measured = [abs(n) for n in numbers if n % 1]
    assert not [n for n in measured if any(abs(n - v) < 1e-3 for v in secret)]
    for value in secret:
        assert f"{value:.2f}" not in text and f"{value:.4f}" not in text
    assert "point=" not in text and "distance" not in text
    assert "NYZ" not in text


# ---------------------------------------------------------------------------
# The host by itself
# ---------------------------------------------------------------------------


async def test_a_poll_still_running_at_unload_cannot_take_the_dataset_up_again(
    hass, storage, dataset
):
    """Nothing would let go of it afterwards."""
    provider = NWSProvider()
    host = NWSLocalHost(hass, "entry-x")
    await host.async_attach(provider)
    local = provider.local
    assert local is not None
    assert len(await local.zones()) == 768

    await host.async_detach()

    assert provider.local is None
    assert not async_get_zone_data(hass).loaded
    with pytest.raises(ProviderError, match="being unloaded"):
        await local.zones()
    assert not async_get_zone_data(hass).loaded


async def test_an_unload_while_the_dataset_is_being_read_does_not_leave_it_held(
    hass, storage, dataset, lattice, monkeypatch
):
    """The first poll is reading the file when the entry is unloaded. The
    read finishes afterwards; what it read must be let go of, and the poll
    must fail."""
    reading, finish = threading.Event(), threading.Event()

    def slow(_path):
        reading.set()
        assert finish.wait(10)
        return lattice, next(iter(nws_zone_data.KNOWN_ZONE_DATA))

    monkeypatch.setattr(nws_zone_data, "read_verified", slow)
    provider = NWSProvider()
    host = NWSLocalHost(hass, "entry-x")
    await host.async_attach(provider)
    assert provider.local is not None
    poll = hass.async_create_task(provider.local.zones())
    assert await hass.async_add_executor_job(reading.wait, 10)

    await host.async_detach()
    finish.set()

    with pytest.raises(ProviderError, match="being unloaded"):
        await poll
    assert not async_get_zone_data(hass).loaded


async def test_a_dataset_that_cannot_be_used_is_the_provider_s_own_kind_of_failure(
    hass, storage, dataset
):
    dataset["there"] = False
    provider = NWSProvider()
    await NWSLocalHost(hass, "entry-x").async_attach(provider)
    assert provider.local is not None

    with pytest.raises(ProviderError, match="NWS zone data missing"):
        await provider.local.zones()


async def test_records_are_remembered_unless_every_entry_has_it_off(
    hass, storage, dataset
):
    """One set of records, so one answer: an entry that remembers keeps them
    for the one that does not."""

    def travel(provider: NWSProvider, owner: str) -> None:
        assert provider.local is not None
        for step in range(3):
            provider.local.locks.lock_for(
                36.0 + 2.0 * step,
                -75.0,
                radius_km=100.0,
                hysteresis_pct=50.0,
                today=1,
                owner=owner,
            )

    remembering, forgetting = NWSProvider(), NWSProvider()
    keeps = NWSLocalHost(hass, "a")
    await keeps.async_attach(remembering)
    await NWSLocalHost(hass, "b", remember=False).async_attach(forgetting)
    assert remembering.local is not None and forgetting.local is not None
    assert remembering.local.locks is forgetting.local.locks
    assert (remembering.local.owner, forgetting.local.owner) == ("a", "b")
    assert (remembering.local.remember, forgetting.local.remember) == (True, False)

    travel(forgetting, "b")
    assert len(forgetting.local.locks) == 3  # "a" remembers

    await keeps.async_detach()  # only "b" claims the records now
    travel(forgetting, "b")
    assert len(forgetting.local.locks) == 1


async def test_a_record_made_by_a_poll_that_then_fails_is_still_written(
    hass, storage, dataset, monkeypatch
):
    """The record is made before anything is asked. If the request then
    fails, the next poll must find the same record and not draw another."""
    provider = NWSProvider()
    host = NWSLocalHost(hass, "entry-x")
    await host.async_attach(provider)

    async def down(_session, _url, *, user_agent=None):
        raise ProviderError("NWS API returned 503")

    monkeypatch.setattr(provider, "_fetch_page", down)
    with pytest.raises(ProviderError):
        await provider.async_fetch(
            None, {"tracker_entity": "t", "gps_loc": "40.25,-74.25"}, _OPTIONS
        )
    await _after_the_save_delay(hass)

    file = storage / "cap_alerts.nws_locks"
    assert len(json.loads(file.read_text())["data"]["records"]) == 1
    await host.async_detach()


def test_the_alert_helper_is_the_one_the_provider_tests_use():
    """These tests lean on the provider tests' stand-ins; this keeps the
    lean visible if they change."""
    assert _alert(1, [0])["properties"]["geocode"]["UGC"] == ["NYZ000"]


# ---------------------------------------------------------------------------
# How long the records are kept
# ---------------------------------------------------------------------------


async def _restarted(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """The check made once a run, made again as at the next start."""
    hass.data[DOMAIN].pop("nws_locks_checked", None)
    if entry.state is ConfigEntryState.LOADED:
        assert await hass.config_entries.async_reload(entry.entry_id)
    else:
        assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_an_entry_removed_and_added_again_asks_from_the_same_centre(
    hass, storage, dataset, service
):
    """Removing an entry and adding it back is part of setting things up. The
    new entry takes the record up again, so NWS is asked exactly what it was
    asked before, and the mark goes."""
    entry = _entry(hass)
    await _set_up(hass, entry)
    await _after_the_save_delay(hass)
    asked = sorted(set(service.urls))
    records = _stored(storage)["records"]
    await _remove(hass, entry)
    assert _stored(storage)["retired_on"] == _today()

    again = _other_entry(hass, "nws-local-again", **_OPTIONS)
    service.urls.clear()
    await _set_up(hass, again)
    await _after_the_save_delay(hass)

    assert sorted(set(service.urls)) == asked
    stored = _stored(storage)
    assert "retired_on" not in stored
    assert stored["records"] == records
    assert stored["in_force"] == {again.entry_id: 0}


async def test_turning_local_mode_off_keeps_every_record_without_a_time_limit(
    hass, storage, dataset, service, freezer
):
    """Turned off for a while, to work round something or to try something,
    and on again later: nothing is lost, nothing is ever marked, and NWS is
    asked from the same centre as before."""
    entry = _entry(hass)
    await _set_up(hass, entry)
    await _after_the_save_delay(hass)
    asked = sorted(set(service.urls))
    by_zone = _other_entry(hass, "nws-by-zone", _BY_ZONE)
    await _set_up(hass, by_zone)
    before = _stored(storage)

    # The entry reloads and asks by point; the stand-in service here answers
    # only by zone, so its state after that is not what is looked at.
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "local_zones": False}
    )
    await hass.async_block_till_done()
    assert not local_mode(entry.data, entry.options)[0]

    freezer.move_to(dt_util.utcnow() + timedelta(days=3 * 365))
    await _restarted(hass, by_zone)

    assert _stored(storage) == before

    service.urls.clear()
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "local_zones": True}
    )
    # Left retrying by the stand-in, the entry has no update listener, so it
    # is reloaded here as a loaded entry would be by the change.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert sorted(set(service.urls)) == asked


async def _local_mode_off(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "local_zones": False}
    )
    await hass.async_block_till_done()
    assert not local_mode(entry.data, entry.options)[0]


async def test_removing_an_entry_that_never_used_local_mode_marks_nothing(
    hass, storage, dataset, service, freezer
):
    """Local mode turned off, and then another entry removed: the records
    belong to no entry in local mode, but the one removed had no part in
    them, so they stay unmarked and are not deleted."""
    local = _entry(hass)
    by_zone = _other_entry(hass, "nws-by-zone", _BY_ZONE)
    kept = _other_entry(hass, "nws-by-zone-2", {"provider": "nws", "zone_id": "NYZ072"})
    await _set_up_all(hass, local, by_zone, kept)
    await _after_the_save_delay(hass)
    await _local_mode_off(hass, local)
    before = _stored(storage)

    await _remove(hass, by_zone)

    assert _stored(storage) == before
    assert "retired_on" not in before
    freezer.move_to(dt_util.utcnow() + timedelta(days=3 * 365))
    await _restarted(hass, kept)
    assert _stored(storage) == before


async def test_an_entry_that_left_local_mode_gives_up_its_record_when_removed(
    hass, storage, dataset, service
):
    """It kept its record in force for its return; removed while another
    entry is in local mode, it gives the record up and marks nothing."""
    first = _entry(hass)
    second = MockConfigEntry(
        domain=DOMAIN,
        data={"provider": "nws", "gps_loc": "41.75,-72.75"},
        options=dict(_OPTIONS),
        unique_id="nws-local-test-2",
    )
    second.add_to_hass(hass)
    await _set_up(hass, first)
    await _after_the_save_delay(hass)
    await _local_mode_off(hass, first)
    assert first.entry_id in _stored(storage)["in_force"]

    await _remove(hass, first)

    stored = _stored(storage)
    assert first.entry_id not in stored["in_force"]
    assert second.entry_id in stored["in_force"]
    assert "retired_on" not in stored


async def test_the_last_entry_with_a_part_in_the_records_marks_them(
    hass, storage, dataset, service
):
    """The entry turned local mode off but still holds its record. When it
    is removed and no entry is in local mode, it was the last to use the
    records, so they are marked and go after their time."""
    local = _entry(hass)
    by_zone = _other_entry(hass, "nws-by-zone", _BY_ZONE)
    await _set_up_all(hass, local, by_zone)
    await _after_the_save_delay(hass)
    await _local_mode_off(hass, local)

    await _remove(hass, local)

    stored = _stored(storage)
    assert local.entry_id not in stored["in_force"]
    assert stored["retired_on"] == _today()


async def test_marked_records_are_kept_90_days_then_go_at_the_next_start(
    hass, storage, dataset, service, freezer
):
    local = _entry(hass)
    by_zone = _other_entry(hass, "nws-by-zone", _BY_ZONE)
    await _set_up_all(hass, local, by_zone)
    await _after_the_save_delay(hass)
    await _remove(hass, local)
    marked = _stored(storage)["retired_on"]
    start = dt_util.utcnow()

    assert LOCK_KEEP_DAYS == 90
    freezer.move_to(start + timedelta(days=89))
    await _restarted(hass, by_zone)
    assert _stored(storage)["retired_on"] == marked

    freezer.move_to(start + timedelta(days=90))
    await _restarted(hass, by_zone)
    assert not _lock_file(storage, local).exists()


async def test_a_disabled_entry_in_local_mode_keeps_the_records_unmarked(
    hass, storage, dataset, service, freezer
):
    """It uses the records when it is enabled again, so removing the other
    entry is not removing the last one."""
    local = _entry(hass)
    resting = _other_entry(hass, "nws-local-resting", _DATA, **_OPTIONS)
    await _set_up_all(hass, local, resting)
    await _after_the_save_delay(hass)
    await hass.config_entries.async_set_disabled_by(
        resting.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    await _remove(hass, local)
    assert "retired_on" not in _stored(storage)

    by_zone = _other_entry(hass, "nws-by-zone", _BY_ZONE)
    freezer.move_to(dt_util.utcnow() + timedelta(days=3 * 365))
    await _restarted(hass, by_zone)
    assert _lock_file(storage, local).exists()


async def test_an_installation_that_never_used_local_mode_gets_no_lock_file(
    hass, storage, service
):
    by_zone = _other_entry(hass, "nws-by-zone", _BY_ZONE)
    await _set_up(hass, by_zone)
    await _remove(hass, by_zone)
    await _after_the_save_delay(hass)

    assert not (storage / "cap_alerts.nws_locks").exists()
