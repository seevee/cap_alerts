"""Config-entry diagnostics — the support artifact (issue #134).

Two things are being pinned here. The payload has to *answer* a report: which
source, which query, when it last worked, which convention row matched. And it
has to be safe to paste into a public issue, which means no coordinates and no
tracker entity id anywhere in the serialized bytes — not in entry data, not in
the resolved data a tracker produced, and not inside a provider URL built from
either.

Most tests drive the payload builder against a stub coordinator, since what is
under test is the rendering rather than the fetch. One goes through Home
Assistant's own download view, which is the only way to catch a payload that
builds fine and then fails to serialize.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.cap_alerts import diagnostics
from custom_components.cap_alerts.const import (
    CONF_COUNTRY,
    CONF_COUNTRY_ENTITY,
    CONF_FEED_SOURCE,
    CONF_GPS_LOC,
    CONF_LANGUAGE,
    CONF_PROVIDER,
    CONF_PROVINCE,
    CONF_TRACKER_ENTITY,
    CONF_ZONE_ID,
    NAAD_STREAM_HOST,
)
from custom_components.cap_alerts.coordinator import AlertsDataUpdateCoordinator
from custom_components.cap_alerts.geometry_store import GeometryStore
from custom_components.cap_alerts.providers import ProviderError
from custom_components.cap_alerts.providers.meteoalarm_conventions import (
    FMI_SENDER,
    METEOFRANCE_SENDER,
)
from custom_components.cap_alerts.sensor import _alert_object_id, _short_hash
from tests.conftest import make_alert
from tests.ha_testing import (
    MockConfigEntry,
    get_diagnostics_for_config_entry,
)

DOMAIN = "cap_alerts"
FEED = "https://rss.alertready.ca/"
REDACTED = "**REDACTED**"


class _StubCoordinator:
    """Everything ``async_get_config_entry_diagnostics`` reads off a coordinator.

    A real one needs a provider, a store and a running HA instance; none of
    that changes what the payload looks like.
    """

    def __init__(
        self,
        *,
        alerts=None,
        resolved_config=None,
        resolved_options=None,
        last_success=None,
        last_change=None,
        last_failure=None,
        failure_error=None,
        success=True,
        streaming=False,
        connected=False,
        live_documents=0,
        last_backfill=None,
        repository_recovered=0,
        interval_seconds=300,
        geometry_store=None,
        authority_feed_url=None,
        authority_index=None,
        local_state=None,
        seeded_at_boot=0,
        last_saved=None,
    ) -> None:
        # What the restart restore reports (issue #350).
        self.seeded_at_boot = seeded_at_boot
        self.last_saved = last_saved
        self.data = {a.id: a for a in (alerts or [])}
        # What the WMO provider exposes once its registry read succeeded; the
        # other providers have no such attribute and the payload reads None.
        self.provider = SimpleNamespace(
            authority_feed_url=authority_feed_url,
            authority_index=authority_index,
            # What the NWS provider reports of local mode (#316).
            local_state=local_state,
        )
        self.geometry_store = geometry_store or GeometryStore()
        self._resolved_config = resolved_config
        self._resolved_options = resolved_options
        self.last_update_success = success
        self.last_update_success_time = last_success
        self.last_change_time = last_change
        self.last_update_failure_time = last_failure
        self.last_update_failure = failure_error
        self.update_interval = timedelta(seconds=interval_seconds)
        self.streaming = streaming
        self.stream_connected = connected
        # What ``NAADIngest.diagnostics`` reports, as the coordinator relays it.
        self.ingest_diagnostics = (
            {
                "connected": connected,
                "endpoint": f"{NAAD_STREAM_HOST}:8443",
                "live_documents": live_documents,
                "last_backfill": (
                    last_backfill.isoformat() if last_backfill is not None else None
                ),
                "repository": "https://cap.alertready.ca",
                "repository_recovered": repository_recovered,
            }
            if streaming
            else None
        )
        self._entry = None

    def bind(self, entry) -> _StubCoordinator:
        self._entry = entry
        return self

    @property
    def resolved_config(self):
        if self._resolved_config is None:
            return self._entry.data
        return self._resolved_config

    @property
    def resolved_options(self):
        if self._resolved_options is None:
            return self._entry.options
        return self._resolved_options


def _entry(data, options=None, **coordinator_kwargs) -> MockConfigEntry:
    entry = MockConfigEntry(domain=DOMAIN, data=data, options=options or {})
    entry.runtime_data = _StubCoordinator(**coordinator_kwargs).bind(entry)
    return entry


async def _payload(hass, entry) -> dict:
    return await diagnostics.async_get_config_entry_diagnostics(hass, entry)


# ---------------------------------------------------------------------------
# What the payload answers
# ---------------------------------------------------------------------------


async def test_reports_provider_scope_and_endpoint(hass):
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        last_success=datetime(2026, 8, 12, 10, 0, tzinfo=UTC),
        last_change=datetime(2026, 8, 12, 9, 30, tzinfo=UTC),
    )

    payload = await _payload(hass, entry)

    assert payload["entry"]["provider"] == "nws"
    assert payload["entry"]["scope"] == {"mode": "zone", "value": "OHZ049"}
    assert payload["source"]["endpoints"] == [
        "https://api.weather.gov/alerts/active?zone=OHZ049",
        "https://api.weather.gov/alerts?message_type=cancel&zone=OHZ049",
    ]
    assert payload["update"]["last_success"] == "2026-08-12T10:00:00+00:00"
    assert payload["update"]["last_change"] == "2026-08-12T09:30:00+00:00"
    assert payload["update"]["interval_seconds"] == 300
    # A stub coordinator restored nothing and has written nothing.
    assert payload["restore"] == {"seeded_at_boot": 0, "last_saved": None}


# A BBK MoWaS alert as the feed publishes it: the sender is the issuing
# district's station code and the identifier repeats it.
_PLACE_SENDER = "DE-SL-SLS-W038"
_PLACE_IDENTIFIER = "mow.DE-SL-SLS-W038-20260904-000"
_PLACE_CODES = {"UGC": ("NYZ072", "NYC061"), "SAME": ("036061",)}
_PLACE_STRINGS = ("SLS-W038", "NYZ072", "NYC061", "036061")


def _held(provider: str):
    return make_alert(
        id="a",
        provider=provider,
        event="Flood Warning",
        identifier=_PLACE_IDENTIFIER,
        sender=_PLACE_SENDER,
        geocodes=_PLACE_CODES,
    )


_BY_POSITION = [
    {CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"},
    {CONF_PROVIDER: "nws", CONF_TRACKER_ENTITY: "device_tracker.phone"},
    {CONF_PROVIDER: "bbk", CONF_GPS_LOC: "52.52,13.405"},
    {
        CONF_PROVIDER: "meteoalarm",
        CONF_COUNTRY_ENTITY: "sensor.phone_country",
        CONF_TRACKER_ENTITY: "device_tracker.phone",
    },
]
_BY_POSITION_IDS = ["gps", "tracker", "bbk gps", "meteoalarm fully mobile"]


@pytest.mark.parametrize("data", _BY_POSITION, ids=_BY_POSITION_IDS)
async def test_an_entry_that_holds_a_position_lists_nothing_that_names_the_place(
    hass, data
):
    """The position is redacted, and an alert at it would give it back: its
    codes name the zone and county, and a BBK sender is the district's
    station code, repeated in the identifier. MeteoAlarm's fully-mobile mode
    reports its country source as the scope, but its tracker does the
    filtering, so it is held to the same rule. The alert is still listed by
    its event and lifecycle."""
    payload = await _payload(hass, _entry(data, alerts=[_held(data[CONF_PROVIDER])]))

    (row,) = payload["alerts"]["entries"]
    assert row["event"] == "Flood Warning"
    withheld = ["id", "entity_id", "geocodes", "identifier", "sender"]
    assert not set(withheld) & set(row)
    assert payload["alerts"]["withheld"] == withheld
    (convention_row,) = payload["conventions"]["rows_in_effect"]
    assert "senders" not in convention_row
    assert convention_row["sender_count"] == 1
    dumped = json.dumps(payload)
    for text in _PLACE_STRINGS:
        assert text not in dumped


@pytest.mark.parametrize(
    "data",
    [
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "NYZ072"},
        {CONF_PROVIDER: "eccc", CONF_PROVINCE: "ON"},
        {CONF_PROVIDER: "meteoalarm", CONF_COUNTRY: "FI"},
        {CONF_PROVIDER: "bbk", CONF_ZONE_ID: "095640000000"},
    ],
    ids=["zone", "province", "country", "bbk district"],
)
async def test_an_entry_configured_by_an_area_keeps_its_alerts_place_fields(hass, data):
    """There the codes and senders say no more than the configuration does,
    and "my filter matches nothing" is answered against them."""
    payload = await _payload(hass, _entry(data, alerts=[_held(data[CONF_PROVIDER])]))

    (row,) = payload["alerts"]["entries"]
    assert row["id"] == "a"
    assert row["geocodes"] == {"UGC": ["NYZ072", "NYC061"], "SAME": ["036061"]}
    assert row["sender"] == _PLACE_SENDER
    assert row["identifier"] == _PLACE_IDENTIFIER
    assert "withheld" not in payload["alerts"]
    (convention_row,) = payload["conventions"]["rows_in_effect"]
    assert convention_row["senders"] == [_PLACE_SENDER]
    assert "sender_count" not in convention_row


_POLYGON = {
    "type": "Polygon",
    "coordinates": [[[-74.1, 40.6], [-73.9, 40.6], [-73.9, 40.8], [-74.1, 40.6]]],
}


async def _holding_one_public_alert(hass, data):
    """An entry with one alert, its entity and its polygon, and the payload.

    Its times fall a day either side of now, to the second, and the set last
    changed when it was sent.
    """
    now = datetime.now(UTC).replace(microsecond=0)
    alert = make_alert(
        id="5f0c3d2a91be",
        provider=data[CONF_PROVIDER],
        event="Flood Warning",
        sent=(now - timedelta(days=1, seconds=11)).isoformat(),
        onset=(now - timedelta(days=1, seconds=7)).isoformat(),
        expires=(now + timedelta(days=1, seconds=13)).isoformat(),
        ends=(now + timedelta(days=1, seconds=17)).isoformat(),
        phase="new",
        geometry=_POLYGON,
    )
    store = GeometryStore()
    changed = datetime.fromisoformat(alert.sent)
    entry = _entry(
        data,
        geometry_store=store,
        last_change=changed,
        last_saved=changed.isoformat(),
    )
    ref = f"{entry.entry_id}:{data[CONF_PROVIDER]}:{alert.id}"
    alert = replace(alert, geometry_ref=ref)
    entry.runtime_data.data = {alert.id: alert}
    await store.put(ref, _POLYGON)
    entry.add_to_hass(hass)
    unique_id = f"{entry.entry_id}_{data[CONF_PROVIDER]}_{alert.id}"
    entity = er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        unique_id,
        suggested_object_id=_alert_object_id(unique_id, alert.event),
        config_entry=entry,
    )
    return entry, alert, entity, await _payload(hass, entry)


def _ways_back(entry, alert) -> dict[str, str]:
    """What a reader can compute from a public alert and look for in the dump.

    The feed publishes everything here but the entry id, which Home Assistant
    puts in the name of the downloaded file.
    """
    unique_id = f"{entry.entry_id}_{alert.provider}_{alert.id}"
    return {
        "the id": alert.id,
        "the entity id": _short_hash(unique_id),
        "sent": alert.sent[:19],
        "onset": alert.onset[:19],
        "expires": alert.expires[:19],
        "ends": alert.ends[:19],
        "the size of its polygon": str(
            len(json.dumps(_POLYGON, separators=(",", ":")))
        ),
    }


@pytest.mark.parametrize("data", _BY_POSITION, ids=_BY_POSITION_IDS)
async def test_a_public_alert_cannot_be_matched_to_one_held_at_a_position(hass, data):
    """An alert's area is public, so whatever says which alert it is gives the
    place the redaction took out. What a stuck entity turns on is still there:
    the event, the phase, whether it has an entity and what has passed."""
    entry, alert, _entity, payload = await _holding_one_public_alert(hass, data)

    dumped = json.dumps(payload)
    found = [name for name, text in _ways_back(entry, alert).items() if text in dumped]
    assert found == []

    (row,) = payload["alerts"]["entries"]
    assert row["event"] == "Flood Warning" and row["phase"] == "new"
    assert row["has_entity"] is True and row["has_geometry"] is True
    assert [row[k] for k in ("sent", "onset", "expires", "ends")] == [
        "past",
        "past",
        "ahead",
        "ahead",
    ]
    assert payload["update"]["last_change"] == alert.sent[:10]
    assert payload["restore"]["last_saved"] == alert.sent[:10]


async def test_an_entry_configured_by_an_area_names_its_alerts_in_full(hass):
    """The control for the test above: every way back is there to be found."""
    entry, alert, entity, payload = await _holding_one_public_alert(
        hass, {CONF_PROVIDER: "nws", CONF_ZONE_ID: "NYZ072"}
    )

    dumped = json.dumps(payload)
    assert all(text in dumped for text in _ways_back(entry, alert).values())
    (row,) = payload["alerts"]["entries"]
    assert row["entity_id"] == entity.entity_id and "has_entity" not in row
    assert payload["update"]["last_change"] == alert.sent
    assert payload["restore"]["last_saved"] == alert.sent


async def test_a_row_at_a_position_says_what_its_feed_sent_for_a_time(hass):
    """A time the feed left out stays out of the row, one that cannot be read
    says so, and an alert still held after it expired shows as that."""
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"},
        alerts=[
            make_alert(id="a", expires="2026-01-01T00:00:00Z", ends="", onset="soon"),
        ],
    )

    payload = await _payload(hass, entry)

    (row,) = payload["alerts"]["entries"]
    assert row["expires"] == "past" and row["onset"] == "unreadable"
    # No entity was registered for it, and nothing had changed or been saved.
    assert not {"ends", "has_entity"} & set(row)
    assert payload["update"]["last_change"] is None
    assert payload["restore"]["last_saved"] is None


@pytest.mark.parametrize(
    ("held", "reported"),
    [(0, 0), (1, 50), (50, 50), (51, 100), (5000, 5000)],
)
async def test_the_polygon_share_at_a_position_is_rounded_up(hass, held, reported):
    """To the next hundredth of the budget, so a share is never reported as
    none while something is stored."""
    store = SimpleNamespace(
        max_bytes=5000, usage=lambda _entry_id: (1, held), has=lambda _ref: True
    )
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"}, geometry_store=store
    )

    assert (await _payload(hass, entry))["geometry"]["stored_bytes"] == reported


@pytest.mark.parametrize("data", _BY_POSITION, ids=_BY_POSITION_IDS)
async def test_an_entry_that_holds_a_position_counts_its_prefixes(hass, data):
    """A geocode prefix is an area code, and on an entry that holds a
    position it is the position's area. How many are set still shows."""
    entry = _entry(data, {"geocode_prefixes": ["NYZ072", "NYC061"]})

    payload = await _payload(hass, entry)

    assert payload["filters"]["geocode_prefixes"] == [REDACTED, REDACTED]
    assert payload["entry"]["options"]["geocode_prefixes"] == REDACTED
    dumped = json.dumps(payload)
    for text in ("NYZ072", "NYC061"):
        assert text not in dumped


async def test_reports_the_failure_that_a_recovery_did_not_erase(hass):
    """A dump is read after the fact, so the last failure has to outlive it."""
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        success=True,
        last_success=datetime(2026, 8, 12, 10, 0, tzinfo=UTC),
        last_failure=datetime(2026, 8, 12, 4, 12, tzinfo=UTC),
        failure_error="nws: timeout after 30s",
    )

    update = (await _payload(hass, entry))["update"]

    assert update["success"] is True
    assert update["last_failure"] == "2026-08-12T04:12:00+00:00"
    assert update["last_failure_error"] == "nws: timeout after 30s"


async def test_reports_eccc_feed_source_and_both_union_hosts(hass):
    entry = _entry({CONF_PROVIDER: "eccc", CONF_PROVINCE: "ON"})

    payload = await _payload(hass, entry)

    assert payload["source"]["feed_source"] == "auto"
    assert len(payload["source"]["endpoints"]) == 2
    assert any("alertready" in url for url in payload["source"]["endpoints"])


async def test_reports_the_pinned_host_when_the_feed_source_is_named(hass):
    entry = _entry(
        {CONF_PROVIDER: "eccc", CONF_PROVINCE: "ON"},
        {"feed_source": "pelmorex"},
    )

    payload = await _payload(hass, entry)

    assert payload["source"]["feed_source"] == "pelmorex"
    assert len(payload["source"]["endpoints"]) == 1
    assert "pelmorex" in payload["source"]["endpoints"][0]


_WMO_MIRROR = "https://severeweather.wmo.int/v2/cap-alerts/th-tmd-en/rss.xml"
_WMO_AUTHORITY = "https://www.tmd.go.th/en/api/xml/CAP"


async def test_reports_wmo_feed_source_and_both_endpoints(hass):
    entry = _entry(
        {CONF_PROVIDER: "wmo", "source_id": "th-tmd-en"},
        authority_feed_url=_WMO_AUTHORITY,
    )

    payload = await _payload(hass, entry)

    assert payload["source"]["feed_source"] == "auto"
    assert payload["source"]["endpoints"] == [_WMO_AUTHORITY, _WMO_MIRROR]


async def test_reports_how_the_wmo_authority_index_is_read(hass):
    """The size and cadence the provider measured (issues #304/#309), verbatim."""
    index = {
        "bytes": 973_000,
        "links": 1000,
        "last_read": "2026-10-20T20:07:11+00:00",
        "reread_interval_s": 1800,
    }
    entry = _entry(
        {CONF_PROVIDER: "wmo", "source_id": "cn-cma-xx"},
        authority_feed_url=_WMO_AUTHORITY,
        authority_index=index,
    )
    payload = await _payload(hass, entry)
    assert payload["source"]["authority_index"] == index

    plain = await _payload(hass, _entry({CONF_PROVIDER: "nws", "zone": "COZ040"}))
    assert plain["source"]["authority_index"] is None


async def test_wmo_endpoints_before_resolution_is_mirror_only(hass):
    """The dump never resolves the registry itself; it reads what the provider has."""
    entry = _entry({CONF_PROVIDER: "wmo", "source_id": "th-tmd-en"})

    payload = await _payload(hass, entry)

    assert payload["source"]["endpoints"] == [_WMO_MIRROR]


async def test_wmo_pinned_feed_source_lists_that_feed_alone(hass):
    pinned = await _payload(
        hass,
        _entry(
            {CONF_PROVIDER: "wmo", "source_id": "th-tmd-en"},
            {CONF_FEED_SOURCE: "authority"},
            authority_feed_url=_WMO_AUTHORITY,
        ),
    )
    assert pinned["source"]["feed_source"] == "authority"
    assert pinned["source"]["endpoints"] == [_WMO_AUTHORITY]

    mirror = await _payload(
        hass,
        _entry(
            {CONF_PROVIDER: "wmo", "source_id": "th-tmd-en"},
            {CONF_FEED_SOURCE: "mirror"},
            authority_feed_url=_WMO_AUTHORITY,
        ),
    )
    assert mirror["source"]["feed_source"] == "mirror"
    assert mirror["source"]["endpoints"] == [_WMO_MIRROR]


async def test_feed_source_is_none_for_providers_without_one(hass):
    entry = _entry({CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"})
    assert (await _payload(hass, entry))["source"]["feed_source"] is None


async def test_reports_stream_state_for_a_streaming_entry(hass):
    entry = _entry(
        {CONF_PROVIDER: "eccc", CONF_PROVINCE: "ON"},
        streaming=True,
        connected=True,
        live_documents=42,
        last_backfill=datetime(2026, 8, 12, 9, 30, tzinfo=UTC),
        repository_recovered=3,
    )

    stream = (await _payload(hass, entry))["stream"]

    assert stream["enabled"] is True
    assert stream["connected"] is True
    assert stream["endpoint"] == f"{NAAD_STREAM_HOST}:8443"
    assert stream["live_documents"] == 42
    assert stream["last_backfill"] == "2026-08-12T09:30:00+00:00"
    # Heartbeat-driven repository recovery (issue #164): the URL names the
    # source, the count says whether it has ever fired on this entry.
    assert stream["repository"] == "https://cap.alertready.ca"
    assert stream["repository_recovered"] == 3


async def test_stream_block_is_present_and_empty_for_a_polling_entry(hass):
    """Streaming being off is an answer; the block should not just vanish."""
    entry = _entry({CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"})

    stream = (await _payload(hass, entry))["stream"]

    assert stream["enabled"] is False
    assert stream["endpoint"] is None
    assert stream["repository"] is None
    assert stream["repository_recovered"] == 0


async def test_reports_configured_and_resolved_language(hass):
    entry = _entry(
        {CONF_PROVIDER: "eccc", CONF_PROVINCE: "QC"},
        {CONF_LANGUAGE: "auto"},
        resolved_options={CONF_LANGUAGE: "fr-CA"},
    )

    language = (await _payload(hass, entry))["filters"]["language"]

    assert language == {"configured": "auto", "resolved": "fr-CA"}


async def test_resolution_that_changed_nothing_reports_nothing(hass):
    """A static zone and a pinned language resolve to themselves, so no diff."""
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        {CONF_LANGUAGE: "en-US"},
    )

    resolved = (await _payload(hass, entry))["entry"]["resolved"]

    assert resolved == {"from_last_update": False}


async def test_resolution_reports_only_the_keys_it_changed(hass):
    entry = _entry(
        {CONF_PROVIDER: "eccc", CONF_PROVINCE: "QC"},
        {CONF_LANGUAGE: "auto", "scan_interval": 300},
        resolved_options={CONF_LANGUAGE: "fr-CA", "scan_interval": 300},
        last_success=datetime(2026, 8, 12, 10, 0, tzinfo=UTC),
    )

    resolved = (await _payload(hass, entry))["entry"]["resolved"]

    assert resolved == {
        "from_last_update": True,
        "options": {CONF_LANGUAGE: "fr-CA"},
    }


async def test_reports_the_active_filters(hass):
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        {"exclude_marine": True, "geocode_prefixes": ["OHZ", "OHC"]},
    )

    filters = (await _payload(hass, entry))["filters"]

    assert filters["exclude_marine"] is True
    assert filters["geocode_prefixes"] == ["OHZ", "OHC"]
    assert filters["include_test_messages"] is False


async def test_counts_split_active_from_upcoming(hass):
    now = datetime.now(UTC)
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        alerts=[
            make_alert(id="a", onset=(now - timedelta(hours=1)).isoformat()),
            make_alert(id="b", onset=(now + timedelta(hours=6)).isoformat()),
            make_alert(id="c"),
        ],
    )

    alerts = (await _payload(hass, entry))["alerts"]

    assert alerts["total"] == 3
    assert (alerts["active"], alerts["upcoming"]) == (2, 1)
    assert "truncated" not in alerts


# ---------------------------------------------------------------------------
# Alert rows: lifecycle, not bodies
# ---------------------------------------------------------------------------


async def test_alert_rows_carry_lifecycle_and_omit_the_body(hass):
    entry = _entry(
        {CONF_PROVIDER: "eccc", CONF_PROVINCE: "ON"},
        alerts=[
            make_alert(
                id="a",
                provider="eccc",
                description="a wall of text",
                instruction="take shelter",
                headline="Wind warning in effect",
                phase="active",
                lifecycle_status="ongoing",
                geometry_ref="entry:eccc:a",
                geometry={"type": "Polygon", "coordinates": []},
            )
        ],
    )

    row = (await _payload(hass, entry))["alerts"]["entries"][0]

    assert row["id"] == "a"
    assert row["phase"] == "active"
    assert row["lifecycle_status"] == "ongoing"
    assert row["has_geometry"] is True
    assert not {"description", "instruction", "headline", "geometry"} & set(row)


async def test_geometry_block_reports_the_share_and_what_fell_out(hass):
    """``has_geometry`` on a row is the ref, and a ref outlives an eviction
    (#197); the geometry block is where the card's 404 becomes visible."""
    polygon = {"type": "Polygon", "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 0]]]}
    store = GeometryStore()
    entry = MockConfigEntry(domain=DOMAIN, data={CONF_PROVIDER: "gdacs"}, options={})
    kept_ref = f"{entry.entry_id}:gdacs:kept"
    gone_ref = f"{entry.entry_id}:gdacs:gone"
    entry.runtime_data = _StubCoordinator(
        alerts=[
            make_alert(id="kept", provider="gdacs", geometry_ref=kept_ref),
            make_alert(id="gone", provider="gdacs", geometry_ref=gone_ref),
            make_alert(id="flat", provider="gdacs"),
        ],
        geometry_store=store,
    ).bind(entry)
    await store.put(kept_ref, polygon)
    await store.put("other-entry:gdacs:x", polygon)

    block = (await _payload(hass, entry))["geometry"]

    assert block["stored_refs"] == 1
    assert block["stored_bytes"] == len(json.dumps(polygon, separators=(",", ":")))
    assert block["budget_bytes"] == store.max_bytes
    assert block["active_without_polygon"] == 1


async def test_alert_rows_drop_what_the_feed_said_nothing_about(hass):
    """Sparse, like `CAPAlert.to_attributes()`. Twenty empty fields bury the answer."""
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        alerts=[make_alert(id="a", event="Tornado Warning", phase="active")],
    )

    row = (await _payload(hass, entry))["alerts"]["entries"][0]

    assert row["event"] == "Tornado Warning"
    # Never set on this alert, so never printed.
    assert not {
        "previous_phase",
        "lifecycle_status",
        "stale",
        "is_marine",
        "phase_changed",
        "has_geometry",
        "ends",
    } & set(row)


async def test_an_alert_row_names_its_entity(hass):
    """A reporter quotes the entity id, not the alert id."""
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        alerts=[make_alert(id="abc123")],
    )
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_nws_abc123",
        suggested_object_id="cap_alert_tornado_warning_3f2a",
        config_entry=entry,
    )

    row = (await _payload(hass, entry))["alerts"]["entries"][0]

    assert row["entity_id"] == "sensor.cap_alert_tornado_warning_3f2a"


async def test_alert_rows_are_capped_and_the_remainder_is_counted(hass):
    entry = _entry(
        {CONF_PROVIDER: "gdacs"},
        alerts=[make_alert(id=f"a{i}", provider="gdacs") for i in range(130)],
    )

    alerts = (await _payload(hass, entry))["alerts"]

    assert alerts["total"] == 130
    assert len(alerts["entries"]) == diagnostics.MAX_ALERT_ROWS
    assert alerts["truncated"] == 130 - diagnostics.MAX_ALERT_ROWS


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


async def test_gps_coordinates_appear_nowhere_in_the_dump(hass):
    entry = _entry({CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"})

    payload = await _payload(hass, entry)

    assert payload["entry"]["scope"] == {"mode": "gps", "value": REDACTED}
    assert payload["entry"]["data"][CONF_GPS_LOC] == REDACTED
    # The NWS query string is built from the location, so redacting the config
    # alone would still leak it through the endpoint.
    assert payload["source"]["endpoints"][0].endswith(f"point={REDACTED}")
    assert "40.7128" not in json.dumps(payload)


async def test_the_last_failure_message_cannot_carry_the_coordinates(hass):
    """A failure string is whatever the last error said; the dump scrubs it anyway.

    The NWS poll URL carries ``point=<lat>,<lon>`` in GPS and tracker modes, and
    an upstream ``str(err)`` quotes the request URL. The field outlives recovery,
    so one hiccup would otherwise put the home position into every later dump
    (hacs/default#11005 review).
    """
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"},
        failure_error=(
            "nws: HTTP 503, message='Service Unavailable', "
            "url='https://api.weather.gov/alerts/active?point=40.7128,-74.006'"
        ),
    )

    payload = await _payload(hass, entry)

    error = payload["update"]["last_failure_error"]
    assert error.startswith("nws: HTTP 503")
    assert error.endswith(f"point={REDACTED}'")
    assert "40.7128" not in json.dumps(payload)


async def test_the_failure_scrub_catches_the_rounded_and_spaced_forms(hass):
    """The provider rounds to 4 places and a tracker resolves with a space, so a
    literal match on the configured value is not enough on its own."""
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.712776,-74.005974"},
        failure_error="nws: HTTP 404 for point=40.7128,-74.006; tracker at 40.71, -74.0",
    )

    error = (await _payload(hass, entry))["update"]["last_failure_error"]

    assert error == f"nws: HTTP 404 for point={REDACTED}; tracker at {REDACTED}"


async def test_the_failure_scrub_leaves_an_ordinary_message_alone(hass):
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        failure_error="nws: timeout after 30s",
    )

    assert (await _payload(hass, entry))["update"][
        "last_failure_error"
    ] == "nws: timeout after 30s"


@pytest.mark.parametrize(
    ("key", "entity_id"),
    [
        (CONF_TRACKER_ENTITY, "device_tracker.janes_phone"),
        (CONF_COUNTRY_ENTITY, "sensor.janes_phone_geocoded_location"),
    ],
)
async def test_the_failure_scrub_takes_out_a_location_entity(hass, key, entity_id):
    """A tracker or country-source id often carries a person's name, and a
    message that names one still cannot carry it into an issue (#386)."""
    entry = _entry(
        {CONF_PROVIDER: "meteoalarm", key: entity_id},
        failure_error=f"meteoalarm: could not resolve {entity_id}",
    )

    payload = await _payload(hass, entry)

    assert payload["update"]["last_failure_error"] == (
        f"meteoalarm: could not resolve {REDACTED}"
    )
    assert "janes_phone" not in json.dumps(payload)


async def test_tracker_and_the_location_it_resolved_to_are_both_redacted(hass):
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_TRACKER_ENTITY: "device_tracker.pixel"},
        resolved_config={
            CONF_PROVIDER: "nws",
            CONF_TRACKER_ENTITY: "device_tracker.pixel",
            CONF_GPS_LOC: "40.7128,-74.006",
        },
    )

    payload = await _payload(hass, entry)
    serialized = json.dumps(payload)

    assert payload["entry"]["scope"] == {"mode": "tracker", "value": REDACTED}
    assert payload["entry"]["resolved"]["data"][CONF_GPS_LOC] == REDACTED
    assert "pixel" not in serialized
    assert "40.7128" not in serialized


async def test_country_source_mode_redacts_the_entity_but_keeps_the_country(hass):
    """MeteoAlarm fully-mobile: the resolved country is the debuggable half."""
    entry = _entry(
        {
            CONF_PROVIDER: "meteoalarm",
            CONF_COUNTRY_ENTITY: "sensor.phone_country",
            CONF_TRACKER_ENTITY: "device_tracker.pixel",
        },
        resolved_config={
            CONF_PROVIDER: "meteoalarm",
            CONF_COUNTRY_ENTITY: "sensor.phone_country",
            CONF_TRACKER_ENTITY: "device_tracker.pixel",
            CONF_COUNTRY: "FR",
        },
    )

    payload = await _payload(hass, entry)

    assert payload["entry"]["scope"] == {"mode": "country_source", "value": REDACTED}
    assert payload["entry"]["resolved"]["data"][CONF_COUNTRY] == "FR"
    assert payload["source"]["endpoints"] == [
        "https://feeds.meteoalarm.org/api/v1/warnings/feeds-france"
    ]
    assert "pixel" not in json.dumps(payload)


async def test_credentials_are_redacted_before_any_provider_needs_them(hass):
    """No shipped provider authenticates; the wiring is here for the first that does."""
    entry = _entry(
        {CONF_PROVIDER: "wmo", "source_id": "in-imd-en", "api_key": "s3cr3t"},
        {"password": "hunter2", "access_token": "abc123"},
    )

    payload = await _payload(hass, entry)
    serialized = json.dumps(payload)

    assert payload["entry"]["data"]["api_key"] == REDACTED
    assert payload["entry"]["options"]["password"] == REDACTED
    assert "s3cr3t" not in serialized
    assert "hunter2" not in serialized
    assert "abc123" not in serialized


async def test_an_entry_with_no_location_yet_reports_no_endpoint(hass):
    """A half-configured NWS entry queries nothing, so it advertises nothing."""
    entry = _entry({CONF_PROVIDER: "nws"})

    assert (await _payload(hass, entry))["source"]["endpoints"] == []


async def test_a_bbk_district_entry_reports_its_dashboard(hass):
    entry = _entry({CONF_PROVIDER: "bbk", CONF_ZONE_ID: "095640000000"})

    payload = await _payload(hass, entry)

    assert payload["entry"]["scope"] == {"mode": "zone", "value": "095640000000"}
    assert payload["source"]["endpoints"] == [
        "https://warnung.bund.de/api31/dashboard/095640000000.json"
    ]


async def test_a_bbk_gps_entry_reports_every_channel_index_and_no_point(hass):
    entry = _entry({CONF_PROVIDER: "bbk", CONF_GPS_LOC: "52.52,13.405"})

    payload = await _payload(hass, entry)

    assert payload["entry"]["scope"]["mode"] == "gps"
    endpoints = payload["source"]["endpoints"]
    assert len(endpoints) == 5
    assert all(url.endswith("/mapData.json") for url in endpoints)
    assert "52.52" not in json.dumps(payload)


async def test_an_au_state_entry_reports_its_feed(hass):
    entry = _entry({CONF_PROVIDER: "au", CONF_PROVINCE: "QLD"})

    payload = await _payload(hass, entry)

    assert payload["entry"]["scope"] == {"mode": "province", "value": "QLD"}
    assert payload["source"]["endpoints"] == [
        (
            "https://publiccontent-gis-psba-qld-gov-au.s3.amazonaws.com"
            "/content/Feeds/BushfireCurrentIncidents/bushfireAlert_capau.xml"
        )
    ]


async def test_a_twc_entry_reports_both_slots(hass):
    entry = _entry({CONF_PROVIDER: "twc", CONF_PROVINCE: "HI"})

    payload = await _payload(hass, entry)

    assert payload["entry"]["scope"] == {"mode": "province", "value": "HI"}
    assert payload["source"]["endpoints"] == [
        "https://www.tsunami.gov/events/json/PHEBWEHW40.json",
        "https://www.tsunami.gov/events/json/PHEBWEHW42.json",
    ]


async def test_a_geosphere_entry_reports_its_endpoint_without_the_point(hass):
    """GeoSphere's poll URL carries the point as two query parameters (#300)."""
    entry = _entry(
        {CONF_PROVIDER: "geosphere", CONF_GPS_LOC: "48.2082,16.3738"},
        failure_error=(
            "geosphere: HTTP 503, message='Service Unavailable', url='https://"
            "warnungen.zamg.at/wsapp/api/getWarningsForCoords?lon=16.3738"
            "&lat=48.2082&lang=de'"
        ),
    )

    payload = await _payload(hass, entry)

    assert payload["source"]["endpoints"] == [
        (
            "https://warnungen.zamg.at/wsapp/api/getWarningsForCoords"
            f"?lon={REDACTED}&lat={REDACTED}"
        )
    ]
    error = payload["update"]["last_failure_error"]
    assert error.endswith(f"?lon={REDACTED}&lat={REDACTED}&lang=de'")
    assert "16.3738" not in json.dumps(payload)
    assert "48.2082" not in json.dumps(payload)


async def test_a_worldwide_entry_reports_a_scope_rather_than_a_gap(hass):
    """GDACS with no GPS filter is fully configured, not half-configured."""
    entry = _entry({CONF_PROVIDER: "gdacs"})

    payload = await _payload(hass, entry)

    assert payload["entry"]["scope"] == {"mode": "global", "value": None}
    assert len(payload["source"]["endpoints"]) == 2


# ---------------------------------------------------------------------------
# Convention rows
# ---------------------------------------------------------------------------


async def test_names_the_sender_dialect_row_and_the_senders_on_it(hass):
    """The row that matched is the first thing a dialect report needs."""
    entry = _entry(
        {CONF_PROVIDER: "meteoalarm", CONF_COUNTRY: "FR"},
        alerts=[
            make_alert(id="a", provider="meteoalarm", sender=METEOFRANCE_SENDER),
            make_alert(id="b", provider="meteoalarm", sender="warnings@dwd.de"),
        ],
    )

    rows = {
        row["key"]: row
        for row in (await _payload(hass, entry))["conventions"]["rows_in_effect"]
    }

    assert set(rows) == {f"meteoalarm/{METEOFRANCE_SENDER}", "meteoalarm"}
    dialect = rows[f"meteoalarm/{METEOFRANCE_SENDER}"]
    assert dialect["senders"] == [METEOFRANCE_SENDER]
    assert dialect["identity"] == "meteofrance_identity"
    assert dialect["keep"] == "meteofrance_is_live_warning"
    # DWD has no entry of its own, so it lands on the provider row.
    assert rows["meteoalarm"]["senders"] == ["warnings@dwd.de"]
    assert rows["meteoalarm"]["identity"] is None


async def test_episode_stages_are_reported_by_slot(hass):
    entry = _entry(
        {CONF_PROVIDER: "meteoalarm", CONF_COUNTRY: "FI"},
        alerts=[make_alert(id="a", provider="meteoalarm", sender=FMI_SENDER)],
    )

    row = (await _payload(hass, entry))["conventions"]["rows_in_effect"][0]

    assert [stage["slot"] for stage in row["stages"]] == ["explode", "merge"]
    assert all(stage["run"] for stage in row["stages"])


async def test_the_provider_row_is_reported_even_with_no_alerts_in_hand(hass):
    """A quiet entry is exactly when a reporter asks what the entry is doing."""
    entry = _entry({CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"})

    conventions = (await _payload(hass, entry))["conventions"]

    assert conventions["rows_in_effect"] == []
    provider_row = conventions["provider_row"]
    assert provider_row["key"] == "nws"
    assert provider_row["severity"] == "nws_vtec_severity"
    assert provider_row["classifies_marine"] is True
    assert "AN" in provider_row["marine_code_prefixes"]
    assert provider_row["discovers_terminations"] is True


async def test_an_unknown_provider_degrades_to_an_empty_row(hass):
    entry = _entry({CONF_PROVIDER: "bom"})

    provider_row = (await _payload(hass, entry))["conventions"]["provider_row"]

    assert provider_row["key"] == "(none)"
    assert provider_row["severity"] is None
    assert provider_row["classifies_marine"] is False


# ---------------------------------------------------------------------------
# What the coordinator has to remember for any of the above to be reportable
# ---------------------------------------------------------------------------
#
# Built with ``object.__new__`` to skip the provider/store wiring these paths
# never touch, the way the resolution tests do.


def _bare_coordinator() -> AlertsDataUpdateCoordinator:
    coordinator = object.__new__(AlertsDataUpdateCoordinator)
    coordinator.last_update_failure = None
    coordinator.last_update_failure_time = None
    return coordinator


async def test_a_failed_update_is_stamped_and_re_raised_untouched():
    coordinator = _bare_coordinator()

    async def _boom():
        raise UpdateFailed("eccc: timeout after 30s")

    coordinator._async_fetch_data = _boom

    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()

    assert coordinator.last_update_failure == "eccc: timeout after 30s"
    assert coordinator.last_update_failure_time is not None


async def test_a_silent_exception_is_recorded_by_type():
    """``str(err)`` is empty for plenty of exceptions; a blank field answers nothing."""
    coordinator = _bare_coordinator()

    async def _boom():
        raise TimeoutError

    coordinator._async_fetch_data = _boom

    with pytest.raises(TimeoutError):
        await coordinator._async_update_data()

    assert coordinator.last_update_failure == "TimeoutError"


async def test_an_http_error_from_the_client_is_reported_without_its_url(monkeypatch):
    """``aiohttp.ClientResponseError.__str__`` quotes the request URL, which in
    NWS GPS mode is ``?point=<lat>,<lon>``. The coordinator keeps the status
    and reason and drops the URL before the message reaches the failure field."""
    import aiohttp
    from yarl import URL

    from custom_components.cap_alerts import coordinator as coordinator_mod

    coordinator = _bare_coordinator()
    coordinator.hass = None
    coordinator._timeout = 30
    coordinator._cap_content_cache = None
    coordinator._user_agent = "test"

    url = URL("https://api.weather.gov/alerts/active?point=40.7128,-74.006")
    request_info = aiohttp.RequestInfo(url, "GET", {}, url)  # type: ignore[arg-type]

    class _Provider:
        name = "nws"

        async def async_fetch(self, session, config, options, **kwargs):
            raise aiohttp.ContentTypeError(
                request_info,
                (),
                status=200,
                message="Attempt to decode JSON with unexpected mimetype: text/html",
            )

    coordinator._provider = _Provider()
    monkeypatch.setattr(coordinator_mod, "async_get_clientsession", lambda hass: None)

    with pytest.raises(ProviderError) as excinfo:
        await coordinator._fetch({}, {})

    message = str(excinfo.value)
    assert message.startswith("nws: HTTP 200 Attempt to decode JSON")
    assert "point=" not in message
    assert "40.7128" not in message


def test_resolved_config_falls_back_to_entry_data_before_the_first_update():
    """Diagnostics is reachable on an entry whose first refresh has not landed."""
    coordinator = _bare_coordinator()
    coordinator.config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        options={CONF_LANGUAGE: "auto"},
    )

    assert coordinator.resolved_config[CONF_ZONE_ID] == "OHZ049"
    assert coordinator.resolved_options[CONF_LANGUAGE] == "auto"


# ---------------------------------------------------------------------------
# Through Home Assistant's own download view
# ---------------------------------------------------------------------------


def _cap_xml(identifier: str, event: str) -> str:
    now = datetime.now(UTC)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<alert xmlns="urn:oasis:names:tc:emergency:cap:1.2">'
        f"<identifier>{identifier}</identifier>"
        f"<sender>CWTO</sender><sent>{(now - timedelta(hours=1)).isoformat()}</sent>"
        "<status>Actual</status><msgType>Alert</msgType><scope>Public</scope>"
        "<info><language>en-CA</language><category>Met</category>"
        f"<event>{event}</event><urgency>Immediate</urgency>"
        "<severity>Moderate</severity><certainty>Likely</certainty>"
        f"<expires>{(now + timedelta(days=1)).isoformat()}</expires>"
        f"<headline>{event} in effect</headline><description>desc</description>"
        "<area><areaDesc>Ottawa</areaDesc>"
        "<polygon>45.0,-76.0 45.0,-75.5 45.5,-75.5 45.5,-76.0 45.0,-76.0</polygon>"
        "<geocode><valueName>profile:CAP-CP:Location:0.3</valueName>"
        "<value>3506008</value></geocode>"
        "</area></info></alert>"
    )


def _atom(cap_url: str) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom" '
        'xmlns:georss="http://www.georss.org/georss">'
        "<entry><id>atom-0</id><title>Warning</title>"
        '<category term="status=Actual"/>'
        "<georss:polygon>45.0 -76.0 45.0 -75.5 45.5 -75.5 45.5 -76.0 "
        "45.0 -76.0</georss:polygon>"
        f'<link type="application/cap+xml" href="{cap_url}"/>'
        "</entry></feed>"
    )


@pytest.mark.asyncio
async def test_download_view_serves_a_live_entry(
    hass, hass_client, aioclient_mock, enable_custom_integrations
):
    """End to end: platform discovered, payload JSON-serializable, alert present."""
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

    payload = await get_diagnostics_for_config_entry(hass, hass_client, entry)

    assert payload["entry"]["provider"] == "eccc"
    assert payload["entry"]["scope"] == {"mode": "province", "value": "ON"}
    assert payload["source"]["endpoints"] == [FEED]
    assert payload["update"]["success"] is True
    assert payload["update"]["last_success"] is not None
    assert payload["entry"]["resolved"]["from_last_update"] is True
    assert payload["entry"]["resolved"]["options"][CONF_LANGUAGE] == "en-CA"
    assert payload["alerts"]["total"] == 1
    row = payload["alerts"]["entries"][0]
    assert row["entity_id"].startswith("sensor.") and "cap_alert_" in row["entity_id"]
    assert row["identifier"] == "urn:oid:A"
    assert row["sender"] == "CWTO"
    assert row["geocodes"]["SGC"] == ["3506008"]
    assert "description" not in row
    assert payload["conventions"]["rows_in_effect"][0]["key"] == "eccc"


async def test_reports_what_the_restore_file_did(hass):
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        seeded_at_boot=3,
        last_saved="2026-08-12T10:05:00+00:00",
    )

    payload = await _payload(hass, entry)

    assert payload["restore"] == {
        "seeded_at_boot": 3,
        "last_saved": "2026-08-12T10:05:00+00:00",
    }


async def test_a_local_mode_entry_reports_a_zone_question_and_no_zones(hass):
    """It asks NWS by a list of zones and not by point, and the dump says so.
    The list is the position to within the offset, so it is replaced."""
    state = {
        "position": "in_coverage",
        "zone_lists": 2,
        "unreadable_records": 0,
        "lists_shortened": False,
        "alerts_in_area_asked": True,
        "alerts_placed": {"at_position": True, "nearby": True, "unplaced": False},
        "lock_records": 3,
    }
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"},
        {"local_zones": True, "radius_km": 100.0},
        local_state=state,
    )

    payload = await _payload(hass, entry)

    endpoints = payload["source"]["endpoints"]
    assert len(endpoints) == 2
    assert all(url.endswith(f"zone={REDACTED}") for url in endpoints)
    assert "point=" not in json.dumps(payload)
    assert "40.7128" not in json.dumps(payload)
    # No entry has asked for the dataset in this test, so none is loaded.
    unloaded = {"loaded": False, "sha256": None, "release_date": None}
    assert payload["source"]["local_mode"] == {**state, "zone_dataset": unloaded}
    assert payload["entry"]["options"]["local_zones"] is True


_ASKED = "https://api.weather.gov/alerts/active"


@pytest.mark.parametrize(
    "data",
    [
        {CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"},
        {CONF_PROVIDER: "nws", CONF_TRACKER_ENTITY: "device_tracker.x"},
    ],
    ids=["fixed", "tracker"],
)
@pytest.mark.parametrize(
    "said",
    [
        f"nws: Cannot reach {_ASKED}?zone=NYZ072,NYC061,NJZ006",
        f"nws: bad URL {_ASKED}?zone=NYZ072%2CNYC061%2Cnjz006&start=2026",
        "nws: gave up at https%3A%2F%2Fapi.weather.gov%3Fzone%3DNYZ072%2CNYC061",
        f"nws: Cannot reach {_ASKED}?zone=NYZ072,NYC06",
        f"nws: Cannot reach {_ASKED}?zone=NYC06",
        "NWS API returned BadRequest: NYZ072 is not a zone",
        "NWS API returned BadRequest: no such zones: ['NYZ072', 'NYC061']",
        "NWS API returned BadRequest: NYZ072,NYC061,NY",
        "NWS API returned NotFound: /zones/forecast/NYZ072",
    ],
    ids=[
        "a quoted address",
        "encoded",
        "encoded whole",
        "cut short",
        "cut in the first",
        "the service naming one",
        "the service naming two",
        "a list cut short",
        "a zone's own address",
    ],
)
async def test_a_failure_message_cannot_name_a_zone_near_the_position(hass, data, said):
    """What an entry in local mode asks is a list of zones around its position.
    A library quoting the address, or NWS naming the zone it refused, would
    put part of that list into the download."""
    entry = _entry(
        data,
        {"local_zones": True},
        local_state={"position": "in_coverage"},
        failure_error=said,
        success=False,
    )

    error = (await _payload(hass, entry))["update"]["last_failure_error"]

    assert REDACTED in error and error.startswith(said[:8])
    assert not re.search(r"(?i)N[YJ][CZ]?\d|\bNY\b", error), error


async def test_an_entry_configured_by_zone_keeps_its_zone_in_a_failure(hass):
    """The zone is that entry's stated scope and is in the download already."""
    said = "NWS API returned NotFound: OHZ049 is not at ?zone=OHZ049"
    entry = _entry(
        {CONF_PROVIDER: "nws", CONF_ZONE_ID: "OHZ049"},
        failure_error=said,
        success=False,
    )

    assert (await _payload(hass, entry))["update"]["last_failure_error"] == said


async def test_an_entry_not_in_local_mode_reports_no_local_mode(hass):
    entry = _entry({CONF_PROVIDER: "nws", CONF_GPS_LOC: "40.7128,-74.006"})

    payload = await _payload(hass, entry)

    assert payload["source"]["local_mode"] is None
    assert all(
        url.endswith(f"point={REDACTED}") for url in payload["source"]["endpoints"]
    )
