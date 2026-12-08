"""The per-entry collection: every live alert shape of one config entry in one
FeatureCollection (issue #489)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from homeassistant.config_entries import ConfigEntryState
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.cap_alerts import views as views_mod
from custom_components.cap_alerts.const import CONF_PROVIDER, CONF_PROVINCE, DOMAIN
from custom_components.cap_alerts.geometry_store import GeometryStore
from custom_components.cap_alerts.model import CAPAlert
from tests.test_diagnostics import FEED, _atom, _cap_xml

ENTRY = "01ENTRY"
POINT = {"type": "Point", "coordinates": [151.2, -33.9]}
SQUARE = {
    "type": "Polygon",
    "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
}


def _alert(alert_id: str, ref: str = "", **kw: Any) -> CAPAlert:
    return CAPAlert(id=alert_id, geometry_ref=ref, **kw)


class _Box:
    """A store, a view over it, and the one entry the view can find."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.store = GeometryStore()
        self.data: dict[str, CAPAlert] = {}
        self.entity_ids: dict[str, str] = {}
        self.dumps = 0
        self.entry: Any = SimpleNamespace(
            domain=DOMAIN,
            state=ConfigEntryState.LOADED,
            runtime_data=SimpleNamespace(
                data=self.data, provider=SimpleNamespace(name="nws")
            ),
        )
        hass = MagicMock()
        hass.config_entries.async_get_entry = lambda entry_id: (
            self.entry if entry_id == ENTRY else None
        )

        async def run(fn: Any, *args: Any) -> Any:
            self.dumps += 1
            return fn(*args)

        hass.async_add_executor_job = run
        monkeypatch.setattr(
            views_mod,
            "alert_entity_lookup",
            lambda _hass, _entry_id, _provider: self.entity_ids.get,
        )
        self.view = views_mod.CapAlertsCollectionView(hass, self.store)

    async def add(self, alert_id: str, geometry: dict[str, Any], **kw: Any) -> str:
        ref = await self.store.put_content(f"{ENTRY}:nws:{alert_id}", geometry)
        self.data[alert_id] = _alert(alert_id, ref, **kw)
        return ref

    async def get(self, entry_id: str = ENTRY, etag: str | None = None) -> Any:
        headers = {"If-None-Match": etag} if etag else {}
        return await self.view.get(SimpleNamespace(headers=headers), entry_id)


@pytest.fixture
def box(monkeypatch: pytest.MonkeyPatch) -> _Box:
    return _Box(monkeypatch)


def _features(resp: Any) -> list[dict[str, Any]]:
    payload = json.loads(resp.body)
    assert payload["type"] == "FeatureCollection"
    return payload["features"]


@pytest.mark.asyncio
async def test_one_feature_per_live_alert_that_has_a_shape(box: _Box):
    await box.add("a", SQUARE, event="Flood Warning")
    await box.add("b", POINT, event="Bush Fire")
    box.data["c"] = _alert("c", event="No shape")
    resp = await box.get()
    assert resp.status == 200
    assert resp.content_type == "application/geo+json"
    assert [(f["id"], f["geometry"]) for f in _features(resp)] == [
        ("a", SQUARE),
        ("b", POINT),
    ]


@pytest.mark.asyncio
async def test_the_feature_id_is_the_alert_id_and_survives_a_new_shape(box: _Box):
    first = await box.add("a", SQUARE)
    before = _features(await box.get())
    second = await box.add("a", POINT)
    after = _features(await box.get())
    assert first != second
    assert before[0]["id"] == after[0]["id"] == "a"
    assert after[0]["geometry"] == POINT


@pytest.mark.asyncio
async def test_properties_are_the_entitys_own_names_and_empty_ones_are_left_out(
    box: _Box,
):
    await box.add(
        "a",
        SQUARE,
        event="Flood Warning",
        headline="Flood Warning until 6 PM",
        severity="Severe",
        severity_normalized="severe",
        onset="2026-12-08T01:00:00+00:00",
        provider="nws",
        parameters={"VTEC": ["/O.NEW.KSGF.FL.W.0074.000000T0000Z-261208T1800Z/"]},
    )
    box.entity_ids["a"] = "sensor.cap_alerts_nws_cap_alert_flood_warning_abc"
    (feature,) = _features(await box.get())
    assert feature["properties"] == {
        "provider": "nws",
        "VTEC": "/O.NEW.KSGF.FL.W.0074.000000T0000Z-261208T1800Z/",
        "event": "Flood Warning",
        "headline": "Flood Warning until 6 PM",
        "severity": "Severe",
        "severity_normalized": "severe",
        "onset": "2026-12-08T01:00:00+00:00",
        "entity_id": "sensor.cap_alerts_nws_cap_alert_flood_warning_abc",
    }


@pytest.mark.asyncio
async def test_an_alert_whose_shape_was_evicted_has_no_feature(box: _Box):
    ref = await box.add("a", SQUARE)
    await box.add("b", POINT)
    await box.store.delete(ref)
    assert [f["id"] for f in _features(await box.get())] == ["b"]


@pytest.mark.asyncio
async def test_an_entry_with_no_shapes_is_an_empty_collection_not_an_error(
    box: _Box,
):
    resp = await box.get()
    assert resp.status == 200
    assert _features(resp) == []


@pytest.mark.asyncio
async def test_an_unchanged_entry_answers_304_and_builds_the_body_once(box: _Box):
    await box.add("a", SQUARE, event="Flood Warning")
    first = await box.get()
    etag = first.headers["ETag"]
    again = await box.get(etag=etag)
    assert again.status == 304
    assert not again.body
    assert again.headers["ETag"] == etag
    assert (await box.get()).body == first.body
    assert box.dumps == 1


@pytest.mark.asyncio
async def test_a_new_data_object_with_the_same_alerts_is_still_unchanged(box: _Box):
    # The coordinator replaces its data on every poll, changed or not.
    await box.add("a", SQUARE, event="Flood Warning")
    etag = (await box.get()).headers["ETag"]
    box.entry.runtime_data.data = dict(box.data)
    assert (await box.get(etag=etag)).status == 304
    assert box.dumps == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["shape", "property", "entity", "added", "removed"])
async def test_any_change_a_map_would_draw_gets_a_new_etag_and_body(
    box: _Box, change: str
):
    await box.add("a", SQUARE, event="Flood Warning")
    await box.add("b", POINT)
    etag = (await box.get()).headers["ETag"]
    if change == "shape":
        await box.add("a", POINT, event="Flood Warning")
    elif change == "property":
        box.data["a"] = _alert(
            "a", box.data["a"].geometry_ref, event="Flood Warning", headline="New"
        )
    elif change == "entity":
        box.entity_ids["a"] = "sensor.x"
    elif change == "added":
        await box.add("c", SQUARE)
    else:
        del box.data["b"]
    resp = await box.get(etag=etag)
    assert resp.status == 200
    assert resp.headers["ETag"] != etag
    assert box.dumps == 2


@pytest.mark.asyncio
async def test_the_answer_must_be_revalidated_and_is_never_shared(box: _Box):
    resp = await box.get()
    assert resp.headers["Cache-Control"] == "private, no-cache"


@pytest.mark.asyncio
async def test_an_unknown_entry_is_404(box: _Box):
    assert (await box.get("01NOPE")).status == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "attr, value",
    [("domain", "other"), ("state", ConfigEntryState.NOT_LOADED)],
)
async def test_another_integrations_entry_or_one_not_loaded_is_404(
    box: _Box, attr: str, value: Any
):
    await box.add("a", SQUARE)
    setattr(box.entry, attr, value)
    assert (await box.get()).status == 404


@pytest.mark.asyncio
async def test_an_entry_before_its_first_fetch_is_an_empty_collection(box: _Box):
    box.entry.runtime_data.data = None
    assert _features(await box.get()) == []


@pytest.mark.asyncio
async def test_forgetting_an_entry_drops_the_body_kept_for_it(box: _Box):
    await box.add("a", SQUARE)
    await box.get()
    box.view.forget(ENTRY)
    await box.get()
    assert box.dumps == 2
    box.view.forget("never-seen")


def test_the_collection_path_cannot_be_read_as_a_ref():
    # The per-ref view matches one path segment; this one has two.
    assert views_mod.CapAlertsCollectionView.url.count("/") == (
        views_mod.CapAlertsGeometryView.url.count("/") + 1
    )
    assert views_mod.CapAlertsCollectionView.requires_auth is True


@pytest.mark.asyncio
async def test_through_home_assistant_with_auth_and_without(
    hass, hass_client, hass_client_no_auth, aioclient_mock, enable_custom_integrations
):
    """End to end: the view is registered, needs auth, and answers for a live
    entry with the alert the entry holds; unloading the entry ends that."""
    cap_url = "https://cap.example/a.cap"
    aioclient_mock.get(FEED, text=_atom(cap_url))
    aioclient_mock.get(cap_url, text=_cap_xml("urn:oid:A", "Wind Warning"))
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="ECCC: Ontario",
        data={CONF_PROVIDER: "eccc", CONF_PROVINCE: "ON"},
        options={"streaming": False, "scan_interval": 300, "feed_source": "alertready"},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    url = f"/api/cap_alerts/geometry/entry/{entry.entry_id}"

    assert (await (await hass_client_no_auth()).get(url)).status == 401

    client = await hass_client()
    resp = await client.get(url, allow_redirects=False)
    assert resp.status == 200
    assert resp.content_type == "application/geo+json"
    (feature,) = (await resp.json(content_type=None))["features"]
    (alert,) = entry.runtime_data.data.values()
    assert feature["id"] == alert.id
    assert feature["geometry"]["type"] == "Polygon"
    assert feature["properties"]["event"] == alert.event
    assert feature["properties"]["headline"] == alert.headline
    assert feature["properties"]["entity_id"].startswith("sensor.")

    again = await client.get(url, headers={"If-None-Match": resp.headers["ETag"]})
    assert again.status == 304

    assert await hass.config_entries.async_unload(entry.entry_id)
    assert (await client.get(url)).status == 404


COLOUR = "layer:EC-MSC-SMC:1.1:Colour"


@pytest.mark.asyncio
async def test_a_sources_own_scheme_input_is_a_flat_string_a_map_can_match(
    box: _Box,
):
    # A map may color by the issuer's scheme, not by severity. It matches one
    # top-level string property, so ECCC's colour goes out under ECCC's own
    # name, not inside a nested object.
    ref = await box.add("a", SQUARE, provider="eccc", parameters={COLOUR: "jaune"})
    first = await box.get()
    (feature,) = _features(first)
    assert feature["properties"] == {"provider": "eccc", COLOUR: "jaune"}
    box.data["a"] = _alert("a", ref, provider="eccc", parameters={COLOUR: "orange"})
    again = await box.get(etag=first.headers["ETag"])
    assert again.status == 200
    assert _features(again)[0]["properties"][COLOUR] == "orange"


@pytest.mark.parametrize(
    "parameters, expected",
    [
        (None, {}),
        ({}, {}),
        ({"alertlevel": "Orange"}, {"alertlevel": "Orange"}),
        # NWS publishes every parameter as a one-element list.
        ({"AWIPSidentifier": ["FLWSGF"]}, {"AWIPSidentifier": "FLWSGF"}),
        ({"warnstufeid": 2, "IsFire": True}, {"warnstufeid": 2, "IsFire": True}),
        # No single value to match: several values, a structure, nothing.
        ({"SAME": ["029217", "029011"]}, {}),
        ({"nested": {"a": "b"}, "wrapped": [{"a": "b"}]}, {}),
        ({"blank": "", "empty": [], "wrapped_blank": [""], "none": None}, {}),
    ],
)
def test_parameters_go_out_one_value_each(parameters: Any, expected: Any):
    assert views_mod._flat_parameters(parameters) == expected


@pytest.mark.asyncio
async def test_a_parameter_never_takes_one_of_our_own_names(box: _Box):
    await box.add(
        "a",
        SQUARE,
        event="Bush Fire",
        parameters={"event": "theirs", "entity_id": "theirs", "Status": "Going"},
    )
    box.entity_ids["a"] = "sensor.ours"
    (feature,) = _features(await box.get())
    assert feature["properties"] == {
        "event": "Bush Fire",
        "entity_id": "sensor.ours",
        "Status": "Going",
    }
