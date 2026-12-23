"""How the NWS provider reads a reply: record by record, page by page, to a size.

A reply is many alerts. One record that cannot be read is set aside and the
rest are returned; the pages of a reply come from the service's own host; and
a reply is read only up to a ceiling. These hold for every NWS entry, by
zone and by point.
"""

from __future__ import annotations

import json
from dataclasses import fields, replace
from typing import Any

import pytest
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.json import json_bytes

from custom_components.cap_alerts.normalize import normalize_alerts
from custom_components.cap_alerts.providers import ProviderError
from custom_components.cap_alerts.providers import nws as nws_mod
from custom_components.cap_alerts.providers.nws import NWSProvider
from tests.ha_testing import MockConfigEntry

_ZONE = {"zone_id": "NYZ072"}
_ACTIVE = f"{nws_mod.NWS_API_BASE}?zone=NYZ072"
_GEOJSON = {"Content-Type": "application/geo+json"}


def _record(
    number: int, *, action: str = "NEW", msg_type: str = "Alert"
) -> dict[str, Any]:
    return {
        "geometry": None,
        "properties": {
            "id": f"https://api.weather.gov/alerts/urn:oid:{number:04d}.{action}",
            "event": "Severe Thunderstorm Warning",
            "messageType": msg_type,
            "status": "Actual",
            "severity": "Severe",
            "expires": "2099-01-01T00:00:00+00:00",
            "affectedZones": ["https://api.weather.gov/zones/forecast/NYZ072"],
            "geocode": {"UGC": ["NYZ072"]},
            "parameters": {
                "VTEC": [
                    f"/O.{action}.KOKX.SV.W.{number:04d}.260414T1947Z-260414T2045Z/"
                ]
            },
        },
    }


def _reply(features: Any, **extra: Any) -> dict[str, Any]:
    return {"type": "FeatureCollection", "features": features, **extra}


def _damaged(how: str) -> Any:
    record = _record(99)
    props = record["properties"]
    if how == "not a record":
        return "an alert"
    if how == "nothing":
        return None
    if how == "a list":
        return [1, 2, 3]
    if how == "no properties":
        return {"geometry": None}
    if how == "properties are text":
        return {"properties": "x"}
    if how == "no address of its own":
        del props["id"]
    elif how == "no event":
        props["event"] = "   "
    elif how == "a list for its headline":
        props["headline"] = ["two", "headlines"]
    elif how == "a number for its sender":
        props["senderName"] = 7
    elif how == "geocode is text":
        props["geocode"] = "NYZ072"
    elif how == "parameters are a list":
        props["parameters"] = ["VTEC"]
    elif how == "zones are a number":
        props["affectedZones"] = 12
    elif how == "a reference that is a list":
        props["references"] = [{"identifier": ["urn:oid:1", "urn:oid:2"]}]
    elif how == "a reference that is an object":
        props["references"] = [{"identifier": {"a": 1}}]
    elif how == "a geocode that is a number":
        props["geocode"] = {"UGC": ["NYZ072", 7], "SAME": [36061]}
    return record


_DAMAGE = [
    "not a record",
    "nothing",
    "a list",
    "no properties",
    "properties are text",
    "no address of its own",
    "no event",
    "a list for its headline",
    "a number for its sender",
    "geocode is text",
    "parameters are a list",
    "zones are a number",
    "a reference that is a list",
    "a reference that is an object",
    "a geocode that is a number",
]


async def _poll(hass, provider: NWSProvider, config: dict[str, Any] = _ZONE):
    return await provider.async_fetch(async_get_clientsession(hass), config, {})


# ---------------------------------------------------------------------------
# Record by record
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("how", _DAMAGE)
async def test_a_record_that_cannot_be_read_does_not_cost_the_others(
    hass, aioclient_mock, caplog, how
):
    """The alerts around it are returned, in their order, and the entry
    stays available. It used to be that such a record failed the poll."""
    features = [_record(1), _damaged(how), _record(2)]
    aioclient_mock.get(_ACTIVE, json=_reply(features), headers=_GEOJSON)

    alerts = await _poll(hass, NWSProvider())

    assert [alert.identifier[-8:] for alert in alerts] == ["0001.NEW", "0002.NEW"]
    assert caplog.text.count("could not be read and were set aside") == 1
    assert "1 alert record(s)" in caplog.text


def _serve(aioclient_mock, features: list[Any]) -> None:
    """One reply for the active alerts, and no cancellations."""
    aioclient_mock.clear_requests()
    aioclient_mock.get(_ACTIVE, json=_reply(features), headers=_GEOJSON)
    aioclient_mock.get(nws_mod.NWS_ALL_BASE, json=_reply([]), headers=_GEOJSON)


async def test_records_set_aside_are_reported_once_per_run_of_them(
    hass, aioclient_mock, caplog
):
    provider = NWSProvider()
    _serve(aioclient_mock, [_record(1), None, "x"])
    for _ in range(3):
        await _poll(hass, provider)
    warned = [r for r in caplog.records if "were set aside" in r.getMessage()]
    assert len(warned) == 1 and warned[0].levelname == "WARNING"
    assert "2 alert record(s)" in caplog.text

    _serve(aioclient_mock, [_record(1)])
    await _poll(hass, provider)  # a clean poll ends the run
    _serve(aioclient_mock, [None, _record(1)])
    await _poll(hass, provider)
    assert caplog.text.count("were set aside") == 2


async def test_a_reply_of_whole_records_reports_nothing(hass, aioclient_mock, caplog):
    aioclient_mock.get(_ACTIVE, json=_reply([_record(1), _record(2)]), headers=_GEOJSON)
    assert len(await _poll(hass, NWSProvider())) == 2
    assert "set aside" not in caplog.text


@pytest.mark.parametrize(
    "how", ["not a record", "no properties", "a list for its headline"]
)
async def test_a_cancellation_that_cannot_be_read_does_not_stop_the_others(
    hass, aioclient_mock, how
):
    """An alert seen on one poll is gone from the next, and the lookup for
    cancellations holds the one that ended it beside a record that cannot
    be read."""
    provider = NWSProvider()
    aioclient_mock.get(_ACTIVE, json=_reply([_record(1)]), headers=_GEOJSON)
    (seen,) = await _poll(hass, provider)

    aioclient_mock.clear_requests()
    aioclient_mock.get(_ACTIVE, json=_reply([]), headers=_GEOJSON)
    cancel = _record(1, action="CAN", msg_type="Cancel")
    aioclient_mock.get(
        nws_mod.NWS_ALL_BASE,
        json=_reply([_damaged(how), cancel]),
        headers=_GEOJSON,
    )

    (ended,) = await _poll(hass, provider)

    assert ended.id == seen.id and ended.msg_type == "Cancel"


@pytest.mark.parametrize("features", [None, {"a": 1}, "alerts", 7])
async def test_a_reply_with_no_list_of_alerts_is_reported_not_read_as_none(
    hass, aioclient_mock, features
):
    """Read as "no alerts", the store would take their absence for their
    end and end every alert the entry holds."""
    aioclient_mock.get(_ACTIVE, json=_reply(features), headers=_GEOJSON)

    with pytest.raises(ProviderError, match="no list of alerts"):
        await _poll(hass, NWSProvider())


async def test_a_reply_that_leaves_the_list_out_is_reported_too(hass, aioclient_mock):
    """NWS sends an empty list when nothing is in effect (208 bytes,
    measured). A reply with no list at all is something else."""
    aioclient_mock.get(_ACTIVE, json={"type": "FeatureCollection"}, headers=_GEOJSON)

    with pytest.raises(ProviderError, match="no list of alerts"):
        await _poll(hass, NWSProvider())


_RING = [[-74.0, 40.7], [-73.9, 40.7], [-73.9, 40.8], [-74.0, 40.7]]


@pytest.mark.parametrize(
    "geometry",
    [
        "a polygon",
        7,
        True,
        ["Polygon", _RING],
        {"coordinates": [_RING]},
        {"type": 3, "coordinates": [_RING]},
        {"type": "Polygon", "coordinates": {"0": _RING}},
        {"type": "Polygon", "coordinates": "x"},
        {"type": "Polygon", "coordinates": [[["a", "b"]]]},
        {"type": "Polygon", "coordinates": [[[1.0]]]},
        {"type": "Polygon", "coordinates": [[[float("nan"), 40.7]]]},
        {"type": "Polygon", "coordinates": [[[float("inf"), 40.7]]]},
        {"type": "Polygon", "coordinates": [[[True, False]]]},
        {"type": "Polygon", "coordinates": [[[10**400, 40.7]]]},
        {"type": "Polygon", "coordinates": [[[-74.0, -(10**400)]]]},
        {"type": "Point", "coordinates": [[-74.0, 40.7]]},
        {"type": "MultiPolygon", "coordinates": [_RING]},
        {"type": "GeometryCollection", "coordinates": {"a": 1}},
    ],
)
async def test_an_alert_whose_geometry_cannot_be_used_is_kept_without_it(
    hass, aioclient_mock, geometry
):
    """The stages after the provider take a geometry's bounds and store it.
    One that is not laid out as its type says failed there, and with it the
    poll, after the record had been read. The alert is still an alert."""
    odd = _record(2)
    odd["geometry"] = geometry
    body = json.dumps(
        _reply([_record(1), odd])
    )  # NaN and Infinity as Python writes them
    aioclient_mock.get(_ACTIVE, text=body, headers=_GEOJSON)

    alerts = await _poll(hass, NWSProvider())

    assert len(alerts) == 2
    assert all(alert.geometry is None for alert in alerts)
    assert len(normalize_alerts(alerts, "entry")) == 2


@pytest.mark.parametrize(
    "geometry",
    [
        {"type": "Point", "coordinates": [-74.0, 40.7]},
        {"type": "Point", "coordinates": [-74.0, 40.7, 12.0]},
        {"type": "MultiPoint", "coordinates": _RING},
        {"type": "LineString", "coordinates": _RING},
        {"type": "Polygon", "coordinates": [_RING]},
        {"type": "Polygon", "coordinates": [_RING, _RING]},
        {"type": "MultiPolygon", "coordinates": [[_RING], [_RING]]},
        {"type": "GeometryCollection", "geometries": []},
    ],
)
async def test_a_geometry_laid_out_as_its_type_says_is_kept_as_it_came(
    hass, aioclient_mock, geometry
):
    whole = _record(1)
    whole["geometry"] = geometry
    aioclient_mock.get(_ACTIVE, json=_reply([whole]), headers=_GEOJSON)

    (alert,) = await _poll(hass, NWSProvider())

    assert alert.geometry == geometry
    assert len(normalize_alerts([alert], "entry")) == 1


# ---------------------------------------------------------------------------
# Half a character
# ---------------------------------------------------------------------------

# One half of a UTF-16 pair, which JSON can spell on its own. It has no UTF-8
# form, so an alert's id could not be hashed from it, which failed the poll,
# nor its attributes written, which left the alert without an entity.
_HALF = "\ud800"


def _with_half(where: str) -> dict[str, Any]:
    record = _record(2)
    props = record["properties"]
    if where == "headline":
        props["headline"] = f"Take cover{_HALF} now"
    elif where == "description":
        props["description"] = f"Take cover{_HALF} now"
    elif where == "areaDesc":
        props["areaDesc"] = f"Kings{_HALF}, NY"
    elif where == "a parameter":
        props["parameters"][f"note{_HALF}"] = [f"Take cover{_HALF} now"]
    else:
        # Without a VTEC the alert's id is made from these.
        del props["parameters"]
        if where == "event":
            props["event"] += _HALF
        elif where == "sender":
            props["sender"] = f"w-nws{_HALF}"
        elif where == "geocode":
            props["geocode"] = {"UGC": ["NYZ072", f"NYZ{_HALF}"]}
        elif where == "id":
            props["id"] += _HALF
    return record


_PLACES = [
    "headline",
    "description",
    "areaDesc",
    "a parameter",
    "event",
    "sender",
    "geocode",
    "id",
]


@pytest.mark.parametrize("where", _PLACES)
async def test_an_alert_with_half_a_character_in_it_is_kept(
    hass, aioclient_mock, caplog, where
):
    """The half is replaced and the rest of the text is as it was sent."""
    features = [_record(1), _with_half(where), _record(3)]
    aioclient_mock.get(_ACTIVE, text=json.dumps(_reply(features)), headers=_GEOJSON)

    alerts = await _poll(hass, NWSProvider())

    assert len({alert.id for alert in alerts}) == 3
    held = json.dumps(
        [
            {field.name: getattr(alert, field.name) for field in fields(alert)}
            for alert in alerts
        ],
        ensure_ascii=False,
        default=dict,
    )
    held.encode()  # raises if any half is left
    assert "\ufffd" in held
    assert "set aside" not in caplog.text


@pytest.mark.parametrize("where", _PLACES)
async def test_an_alert_with_half_a_character_in_it_has_an_entity(
    hass, aioclient_mock, enable_custom_integrations, where
):
    features = [_record(1), _with_half(where), _record(3)]
    aioclient_mock.get(_ACTIVE, text=json.dumps(_reply(features)), headers=_GEOJSON)
    entry = MockConfigEntry(
        domain="cap_alerts", data={"provider": "nws", **_ZONE}, options={}
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    shown = [
        state
        for state in hass.states.async_all("sensor")
        if "event" in state.attributes
    ]
    assert len(shown) == 3
    for state in shown:
        json_bytes(state.as_dict())


@pytest.mark.parametrize(
    "write",
    [
        lambda text: text.encode(),
        lambda text: text.replace("\\ud800", "\\uD800").encode(),
        lambda text: text.replace("\\ud800", _HALF).encode("utf-8", "surrogatepass"),
        lambda text: text.replace("\\ud800", _HALF).encode("utf-16", "surrogatepass"),
        lambda text: text.encode("utf-32"),
    ],
    ids=["escaped", "escaped in capitals", "raw", "raw in UTF-16", "UTF-32"],
)
async def test_half_a_character_is_found_however_it_was_written(
    hass, aioclient_mock, write
):
    body = write(json.dumps(_reply([_with_half("event")])))
    aioclient_mock.get(_ACTIVE, content=body, headers=_GEOJSON)

    (alert,) = await _poll(hass, NWSProvider())

    assert alert.event == "Severe Thunderstorm Warning\ufffd"


@pytest.mark.parametrize("ascii_only", [True, False])
async def test_whole_characters_are_left_alone(hass, aioclient_mock, ascii_only):
    """A pair is one character, and the bytes that lead to a closer look are
    in ordinary text too."""
    text = "Busque refugio \u2614 \U0001f32a \ud55c\uae00 \\ud800"
    whole = _record(1)
    whole["properties"]["headline"] = text
    body = json.dumps(_reply([whole]), ensure_ascii=ascii_only)
    aioclient_mock.get(_ACTIVE, text=body, headers=_GEOJSON)

    (alert,) = await _poll(hass, NWSProvider())

    assert alert.headline == text


def test_text_is_mended_at_any_depth():
    """A reply can be nested deeper than Python can follow by recursion."""
    deep: Any = [_HALF]
    for _ in range(100_000):
        deep = [deep]
    data = {"features": [{_HALF: {"a": [1, None, [_HALF + "b"]]}}], "deep": deep}

    nws_mod._mend_text(data)

    assert data["features"] == [{"\ufffd": {"a": [1, None, ["\ufffdb"]]}}]
    # Taken apart from the outside: comparing or freeing it whole would recurse.
    while isinstance(deep[0], list):
        deep = deep[0]
    assert deep == ["\ufffd"]


# ---------------------------------------------------------------------------
# Whole numbers too long to be one
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("digits", ["9" * 20, "9" * 30, "-" + "9" * 400, "9" * 5000])
async def test_a_long_whole_number_does_not_cost_an_alert(hass, aioclient_mock, digits):
    """Wherever it is, what is left can be written by Home Assistant's JSON.
    One past 4,300 digits used to fail the reading of the whole reply."""
    odd = _record(2)
    odd["properties"]["parameters"]["n"] = ["DIGITS"]
    odd["geometry"] = {
        "type": "Polygon",
        "coordinates": [[[*point, "DIGITS"] for point in _RING]],
    }
    body = json.dumps(_reply([_record(1), odd])).replace('"DIGITS"', digits)
    aioclient_mock.get(_ACTIVE, text=body, headers=_GEOJSON)

    alerts = await _poll(hass, NWSProvider())

    assert len(alerts) == 2
    for alert in normalize_alerts(alerts, "entry"):
        json_bytes(alert.to_attributes())
        json_bytes(alert.geometry)


async def test_a_whole_number_of_ordinary_length_is_read_as_one(hass, aioclient_mock):
    whole = _record(1)
    numbers = [0, -7, 10**17, -(10**16)]
    whole["properties"]["parameters"]["n"] = numbers
    aioclient_mock.get(_ACTIVE, json=_reply([whole]), headers=_GEOJSON)

    (alert,) = await _poll(hass, NWSProvider())

    assert alert.parameters is not None
    read = alert.parameters["n"]
    assert read == numbers and all(type(number) is int for number in read)


def test_an_alert_s_lists_of_text_are_checked_whatever_the_parser_let_by():
    """The parser stops most of these itself today. The check does not lean
    on that: the store looks alerts up by these values."""
    whole = nws_mod._read_record(_record(1))
    assert whole is not None and nws_mod._text_is_text(whole)
    for odd in (
        replace(whole, references=("urn:oid:1", ("a", "b"))),
        replace(whole, references=(7,)),
        replace(whole, geocodes={"UGC": ("NYZ072", 7)}),
        replace(whole, geocodes={3: ("NYZ072",)}),
        replace(whole, event=["a"]),
    ):
        assert not nws_mod._text_is_text(odd)


_TEXT_KEYS = [
    "sent",
    "effective",
    "onset",
    "expires",
    "status",
    "messageType",
    "scope",
    "category",
    "severity",
    "certainty",
    "urgency",
    "response",
    "sender",
    "senderName",
    "headline",
    "description",
    "areaDesc",
    "note",
    "web",
]


@pytest.mark.parametrize("vtec", [True, False])
@pytest.mark.parametrize("key", _TEXT_KEYS)
async def test_a_text_sent_as_null_is_a_text_left_out(hass, aioclient_mock, key, vtec):
    """Two records of one event are merged, which splits, sorts and compares
    their text. A null for the area failed the poll there."""
    nulled, left_out = _record(1), _record(1)
    for number, record in enumerate((nulled, left_out)):
        record["properties"].update(id=f"urn:oid:{number}", areaDesc="Kings, NY")
        if not vtec:
            del record["properties"]["parameters"]
    nulled["properties"][key] = None
    left_out["properties"].pop(key, None)

    for features in ([nulled, _record(2)], [nulled, left_out], [left_out, nulled]):
        _serve(aioclient_mock, features)
        alerts = await _poll(hass, NWSProvider())
        assert alerts
        for alert in alerts:
            missing = [
                field.name
                for field in fields(alert)
                if field.type == "str" and getattr(alert, field.name) is None
            ]
            assert not missing


def test_the_text_fields_checked_are_the_alert_s_own():
    """They are found by their annotation, which is text only while model.py
    imports annotations from __future__. Without that import the list would
    be empty and nothing would be checked, so its length is pinned: a field
    added to or taken from the model changes it, and so does losing one."""
    assert {"id", "event", "headline", "sender_name", "expires"} <= set(
        nws_mod._TEXT_FIELDS
    )
    assert len(nws_mod._TEXT_FIELDS) == 40


@pytest.mark.parametrize("features", [None, {"a": 1}, "alerts"])
async def test_a_cancellation_lookup_with_no_list_ends_nothing_and_fails_nothing(
    hass, aioclient_mock, features
):
    """The lookup is best effort: without it an alert lingers to its expiry,
    which is what happens when it cannot be read."""
    provider = NWSProvider()
    aioclient_mock.get(_ACTIVE, json=_reply([_record(1), _record(2)]), headers=_GEOJSON)
    await _poll(hass, provider)

    aioclient_mock.clear_requests()
    aioclient_mock.get(_ACTIVE, json=_reply([_record(2)]), headers=_GEOJSON)
    aioclient_mock.get(nws_mod.NWS_ALL_BASE, json=_reply(features), headers=_GEOJSON)

    (still,) = await _poll(hass, provider)

    assert still.msg_type != "Cancel"


# ---------------------------------------------------------------------------
# Page by page
# ---------------------------------------------------------------------------


async def test_a_next_page_on_the_service_s_own_host_is_followed(hass, aioclient_mock):
    second = f"{nws_mod.NWS_API_BASE}?zone=NYZ072&cursor=abc"
    # The second page first: the stand-in answers with the first match, and
    # the first page's address is the start of the second's.
    aioclient_mock.get(second, json=_reply([_record(2)]), headers=_GEOJSON)
    aioclient_mock.get(
        _ACTIVE,
        json=_reply([_record(1)], pagination={"next": second}),
        headers=_GEOJSON,
    )

    alerts = await _poll(hass, NWSProvider())

    assert [alert.identifier[-8:] for alert in alerts] == ["0001.NEW", "0002.NEW"]
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [_ACTIVE, second]


@pytest.mark.parametrize(
    "following",
    [
        pytest.param(
            "https://elsewhere.invalid/alerts/active?cursor=abc", id="another host"
        ),
        pytest.param("http://api.weather.gov/alerts/active?cursor=abc", id="not https"),
        pytest.param(
            "https://api.weather.gov:8443/alerts/active?cursor=abc", id="another port"
        ),
        pytest.param("https://someone@api.weather.gov/alerts/active", id="a user name"),
        pytest.param(
            "https://api.weather.gov.elsewhere.invalid/alerts", id="a longer name"
        ),
        pytest.param("/alerts/active?cursor=abc", id="no host at all"),
        pytest.param("//elsewhere.invalid/alerts/active", id="no scheme"),
        pytest.param("https://[::1/alerts", id="not an address"),
        pytest.param("https://xn--/alerts", id="a name that cannot be decoded"),
    ],
)
async def test_a_next_page_anywhere_else_is_not_asked_for(
    hass, aioclient_mock, following
):
    """The pages of one reply come from where the first one did. The poll
    fails and says so, without repeating the address."""
    aioclient_mock.get(
        _ACTIVE,
        json=_reply([_record(1)], pagination={"next": following}),
        headers=_GEOJSON,
    )

    with pytest.raises(ProviderError) as raised:
        await _poll(hass, NWSProvider())

    assert str(raised.value) == "NWS API named a next page that is not on its own host"
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [_ACTIVE]


@pytest.mark.parametrize("following", [None, "", "   ", 7, ["x"], {"next": "x"}])
async def test_a_next_page_that_is_not_text_ends_the_pages(
    hass, aioclient_mock, following
):
    aioclient_mock.get(
        _ACTIVE,
        json=_reply([_record(1)], pagination={"next": following}),
        headers=_GEOJSON,
    )
    assert len(await _poll(hass, NWSProvider())) == 1


@pytest.mark.parametrize(
    "location",
    ["https://api.weather.gov/alerts/moved?zone=NYZ072", "/alerts/moved?zone=NYZ072"],
)
async def test_a_request_sent_on_within_the_service_is_followed(
    hass, aioclient_mock, location
):
    aioclient_mock.get(_ACTIVE, status=301, headers={"Location": location})
    aioclient_mock.get(
        "https://api.weather.gov/alerts/moved?zone=NYZ072",
        json=_reply([_record(1)]),
        headers=_GEOJSON,
    )

    assert len(await _poll(hass, NWSProvider())) == 1


@pytest.mark.parametrize(
    "location",
    [
        "https://elsewhere.example/alerts/active?zone=NYZ072",
        "http://api.weather.gov/alerts/active?zone=NYZ072",
        "http://192.168.1.1/",
        "//elsewhere.example/alerts",
        "https://api.weather.gov:8443/alerts/active",
        "https://user@api.weather.gov/alerts/active",
        "",
    ],
)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_request_sent_on_anywhere_else_is_not_followed(
    hass, aioclient_mock, location, status
):
    aioclient_mock.get(_ACTIVE, status=status, headers={"Location": location})

    with pytest.raises(ProviderError) as raised:
        await _poll(hass, NWSProvider())

    assert "redirected" in str(raised.value)
    assert "example" not in str(raised.value) and "192.168" not in str(raised.value)
    assert [str(call[1]) for call in aioclient_mock.mock_calls] == [_ACTIVE]


async def test_no_request_is_left_to_be_sent_on_unseen(
    hass, aioclient_mock, monkeypatch
):
    """The session would follow a redirect anywhere by itself. Every
    request, the cancellation lookup's too, tells it not to."""
    session = async_get_clientsession(hass)
    asked: list[Any] = []
    real = session.get

    def spy(url: Any, **kwargs: Any) -> Any:
        asked.append(kwargs.get("allow_redirects"))
        return real(url, **kwargs)

    monkeypatch.setattr(session, "get", spy)
    provider = NWSProvider()
    aioclient_mock.get(_ACTIVE, json=_reply([_record(1)]), headers=_GEOJSON)
    aioclient_mock.get(nws_mod.NWS_ALL_BASE, json=_reply([]), headers=_GEOJSON)
    await _poll(hass, provider)
    await _poll(hass, provider)

    assert len(asked) == 3 and asked == [False, False, False]


async def test_a_next_page_is_asked_for_as_it_was_checked(hass, aioclient_mock):
    second = f"{nws_mod.NWS_API_BASE}?zone=NYZ072&cursor=abc"
    aioclient_mock.get(second, json=_reply([_record(2)]), headers=_GEOJSON)
    aioclient_mock.get(
        _ACTIVE,
        json=_reply([_record(1)], pagination={"next": f"  {second}\n"}),
        headers=_GEOJSON,
    )

    assert len(await _poll(hass, NWSProvider())) == 2
    assert nws_mod._next_page({"next": f"  {second}\n"}) == second


async def test_a_request_sent_round_in_circles_is_given_up(hass, aioclient_mock):
    aioclient_mock.get(_ACTIVE, status=302, headers={"Location": _ACTIVE})

    with pytest.raises(ProviderError, match="too many times"):
        await _poll(hass, NWSProvider())

    assert len(aioclient_mock.mock_calls) == nws_mod._MAX_REDIRECTS + 1


# ---------------------------------------------------------------------------
# To a size
# ---------------------------------------------------------------------------


async def test_a_reply_past_the_ceiling_is_not_read_to_its_end(
    hass, aioclient_mock, monkeypatch
):
    monkeypatch.setattr(nws_mod, "MAX_REPLY_BYTES", 4096)
    monkeypatch.setattr(nws_mod, "_REPLY_CHUNK", 512)
    body = json.dumps(_reply([_record(n) for n in range(40)]))
    assert len(body) > 4096 * 3
    aioclient_mock.get(_ACTIVE, text=body, headers=_GEOJSON)
    seen: list[int] = []
    real = nws_mod.json.loads
    monkeypatch.setattr(
        nws_mod.json, "loads", lambda data: seen.append(len(data)) or real(data)
    )

    with pytest.raises(ProviderError) as raised:
        await _poll(hass, NWSProvider())

    assert str(raised.value) == "NWS API reply is larger than 4096 bytes"
    assert seen == []  # nothing of it was parsed


async def test_a_reply_at_the_ceiling_is_read(hass, aioclient_mock, monkeypatch):
    body = json.dumps(_reply([_record(1), _record(2)]))
    monkeypatch.setattr(nws_mod, "MAX_REPLY_BYTES", len(body.encode()))
    monkeypatch.setattr(nws_mod, "_REPLY_CHUNK", 100)
    aioclient_mock.get(_ACTIVE, text=body, headers=_GEOJSON)

    assert len(await _poll(hass, NWSProvider())) == 2


async def test_a_reply_one_byte_past_the_ceiling_is_not_read(
    hass, aioclient_mock, monkeypatch
):
    body = json.dumps(_reply([_record(1), _record(2)]))
    monkeypatch.setattr(nws_mod, "MAX_REPLY_BYTES", len(body.encode()) - 1)
    monkeypatch.setattr(nws_mod, "_REPLY_CHUNK", 100)
    aioclient_mock.get(_ACTIVE, text=body, headers=_GEOJSON)

    with pytest.raises(ProviderError, match="larger than"):
        await _poll(hass, NWSProvider())


def test_the_ceiling_leaves_room_for_the_largest_real_reply():
    """The largest single reply measured, on 1 December 2026, was 196
    alerts in 736,522 bytes. The ceiling is ten times that and no more:
    parsed, JSON can take over twenty times its size in memory."""
    assert nws_mod.MAX_REPLY_BYTES == 8 * 1024 * 1024
    assert nws_mod.MAX_REPLY_BYTES > 10 * 736_522


async def test_the_ceiling_is_over_all_the_pages_of_a_query(
    hass, aioclient_mock, monkeypatch
):
    second = f"{nws_mod.NWS_API_BASE}?zone=NYZ072&cursor=abc"
    one = json.dumps(_reply([_record(1)], pagination={"next": second}))
    two = json.dumps(_reply([_record(2)]))
    aioclient_mock.get(second, text=two, headers=_GEOJSON)  # first match answers
    aioclient_mock.get(_ACTIVE, text=one, headers=_GEOJSON)

    monkeypatch.setattr(nws_mod, "MAX_REPLY_BYTES", len(one) + len(two))
    assert len(await _poll(hass, NWSProvider())) == 2

    monkeypatch.setattr(nws_mod, "MAX_REPLY_BYTES", len(one) + len(two) - 1)
    with pytest.raises(ProviderError, match="larger than"):
        await _poll(hass, NWSProvider())


@pytest.mark.parametrize(
    "body",
    [
        pytest.param('{"type": "FeatureColl', id="cut short"),
        pytest.param("<html>busy</html>", id="a web page"),
        pytest.param("[" * 200_000, id="nested past what can be read"),
        pytest.param("\xff\xfe\x00", id="not text"),
    ],
)
async def test_a_reply_that_is_not_json_is_reported_by_kind(hass, aioclient_mock, body):
    """As a provider error, with the kind of fault and none of the reply."""
    aioclient_mock.get(_ACTIVE, content=body.encode("latin-1"), headers=_GEOJSON)

    with pytest.raises(ProviderError) as raised:
        await _poll(hass, NWSProvider())

    assert str(raised.value).startswith("NWS API returned malformed JSON: ")
    assert len(str(raised.value)) < 80


async def test_what_the_service_says_of_a_fault_is_quoted_in_part(hass, aioclient_mock):
    """An error object arrives with status 200. Its words go into the
    failure message, which is kept and shown, so only their start does."""
    problem = {
        "type": "https://api.weather.gov/problems/" + "x" * 5000,
        "detail": "The zone list is too long. " * 500,
    }
    aioclient_mock.get(_ACTIVE, json=problem, headers=_GEOJSON)

    with pytest.raises(ProviderError) as raised:
        await _poll(hass, NWSProvider())

    message = str(raised.value)
    assert message.startswith("NWS API returned https://api.weather.gov/problems/xxx")
    assert "The zone list is too long." in message
    assert len(message) < 450


async def test_what_is_quoted_cannot_start_a_line_or_move_the_cursor(
    hass, aioclient_mock
):
    """The message goes into the log and into diagnostics."""
    problem = {
        "type": "about:blank",
        "detail": "busy\nERROR forged line\r\x1b[2J\x00end",
    }
    aioclient_mock.get(_ACTIVE, json=problem, headers=_GEOJSON)

    with pytest.raises(ProviderError) as raised:
        await _poll(hass, NWSProvider())

    message = str(raised.value)
    assert message == "NWS API returned about:blank: busy?ERROR forged line??[2J?end"
    assert message.isprintable()


@pytest.mark.parametrize("detail", [None, 7, ["a", "b"], {"a": 1}])
async def test_a_fault_whose_words_are_not_text_is_still_reported(
    hass, aioclient_mock, detail
):
    aioclient_mock.get(
        _ACTIVE, json={"type": "problem", "detail": detail}, headers=_GEOJSON
    )
    with pytest.raises(ProviderError, match="NWS API returned problem: "):
        await _poll(hass, NWSProvider())
