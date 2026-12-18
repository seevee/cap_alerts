"""NWS serves each segment of one product as its own feature, all under one
VTEC event id. The merge stage folds them into one alert (issue #463): one
segment's content whole, the area of all of them, and each segment's own text
in ``segments``. No text is joined. Where the provider placed the alerts itself,
the nearest segment supplies the content."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from custom_components.cap_alerts.conventions import StageContext, conventions_for
from custom_components.cap_alerts.model import CAPAlert
from custom_components.cap_alerts.payload import UNRECORDED_ATTRIBUTES
from custom_components.cap_alerts.providers.nws import _parse_feature
from custom_components.cap_alerts.providers.nws_conventions import (
    collapse_nws_reissues,
    merge_nws_segments,
)
from custom_components.cap_alerts.store import AlertStore

NOW = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)
CTX = StageContext(now=NOW)

VTEC_BOI = "/O.CON.KBOI.WW.Y.0019.261204T1200Z-{end}/"


def _feature(
    oid: str,
    ugc: list[str],
    *,
    area: str,
    what: str,
    vtec: str | None = VTEC_BOI.format(end="261205T1200Z"),
    ends: str | None = "2026-12-05T05:00:00-07:00",
    onset: str = "2026-12-04T05:00:00-07:00",
    expires: str = "2026-12-04T05:00:00-07:00",
    sent: str = "2026-12-03T12:35:00-07:00",
    instruction: str | None = "Slow down and use caution while traveling.",
    geometry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    parameters: dict[str, Any] = {"AWIPSidentifier": ["WSWBOI"]}
    if vtec:
        parameters["VTEC"] = [vtec]
    return {
        "geometry": geometry,
        "properties": {
            "id": f"urn:oid:2.49.0.1.840.0.{oid}.001.1",
            "event": "Winter Weather Advisory",
            "messageType": "Update",
            "status": "Actual",
            "severity": "Moderate",
            "sent": sent,
            "effective": sent,
            "onset": onset,
            "expires": expires,
            "ends": ends,
            "headline": f"Winter Weather Advisory until {ends}",
            "description": f"* WHAT...{what}\n\n* WHERE...{area}.",
            "instruction": instruction,
            "areaDesc": area,
            "geocode": {"UGC": ugc, "SAME": [f"0160{c[-2:]}" for c in ugc]},
            "sender": "w-nws.webmaster@noaa.gov",
            "senderName": "NWS Boise ID",
            "references": [{"identifier": f"urn:oid:prev.{oid}"}],
            "parameters": parameters,
        },
    }


def _highlands(**kw: Any) -> CAPAlert:
    return _parse_feature(
        _feature(
            "aaa", ["IDZ015"], area="Southwest Highlands", what="5 to 10 inches.", **kw
        )
    )


def _valley(**kw: Any) -> CAPAlert:
    return _parse_feature(
        _feature(
            "bbb", ["IDZ016"], area="Western Magic Valley", what="2 to 4 inches.", **kw
        )
    )


def test_segments_share_an_id_before_the_merge():
    # The premise: this is why the store used to keep only one of them.
    assert _highlands().id == _valley().id


def test_segments_of_one_event_become_one_alert_with_both_areas():
    (merged,) = merge_nws_segments([_highlands(), _valley()], CTX)
    assert merged.id == _highlands().id
    assert merged.geocodes["UGC"] == ("IDZ015", "IDZ016")
    assert merged.geocodes["SAME"] == ("016015", "016016")
    assert merged.area_desc == "Southwest Highlands; Western Magic Valley"


def test_the_content_is_one_segments_own_text_never_a_join():
    # Both segments end together, so the tie goes to the later identifier.
    valley = _valley()
    (merged,) = merge_nws_segments([_highlands(), valley], CTX)
    assert merged.description == valley.description
    assert merged.headline == valley.headline
    assert merged.instruction == valley.instruction
    assert "5 to 10 inches" not in merged.description


def test_each_segments_own_text_is_kept_in_segments():
    highlands, valley = _highlands(), _valley()
    (merged,) = merge_nws_segments([valley, highlands], CTX)
    assert merged.segments == (
        {
            "identifier": highlands.identifier,
            "area_desc": "Southwest Highlands",
            "onset": highlands.onset,
            "expires": highlands.expires,
            "ends": highlands.ends,
            "headline": highlands.headline,
            "description": highlands.description,
            "instruction": highlands.instruction,
            "geocodes": {"UGC": ["IDZ015"], "SAME": ["016015"]},
        },
        {
            "identifier": valley.identifier,
            "area_desc": "Western Magic Valley",
            "onset": valley.onset,
            "expires": valley.expires,
            "ends": valley.ends,
            "headline": valley.headline,
            "description": valley.description,
            "instruction": valley.instruction,
            "geocodes": {"UGC": ["IDZ016"], "SAME": ["016016"]},
        },
    )


def test_a_segment_record_omits_what_its_message_left_out():
    (merged,) = merge_nws_segments(
        [_highlands(instruction=None, ends=None), _valley()], CTX
    )
    assert "instruction" not in merged.segments[0]
    assert "ends" not in merged.segments[0]
    assert "instruction" in merged.segments[1]


def test_the_merged_alert_is_the_same_whatever_order_the_feed_used():
    forward = merge_nws_segments([_highlands(), _valley()], CTX)
    backward = merge_nws_segments([_valley(), _highlands()], CTX)
    assert forward == backward


def test_segments_reach_the_attributes_and_stay_out_of_the_recorder():
    (merged,) = merge_nws_segments([_highlands(), _valley()], CTX)
    attrs = merged.to_attributes()
    assert [s["area_desc"] for s in attrs["segments"]] == [
        "Southwest Highlands",
        "Western Magic Valley",
    ]
    assert "segments" in UNRECORDED_ATTRIBUTES
    assert "segments" not in _highlands().to_attributes()


def test_an_area_named_by_two_segments_is_listed_once():
    again = _parse_feature(
        _feature("ccc", ["IDZ016"], area="Southwest Highlands", what="5 to 10 inches.")
    )
    (merged,) = merge_nws_segments([_highlands(), again], CTX)
    assert merged.area_desc == "Southwest Highlands"


def test_end_time_and_headline_come_from_the_segment_that_ends_last():
    late = _valley(
        ends="2026-12-05T13:00:00-07:00", vtec=VTEC_BOI.format(end="261205T2000Z")
    )
    for order in ([_highlands(), late], [late, _highlands()]):
        (merged,) = merge_nws_segments(order, CTX)
        assert merged.ends == "2026-12-05T13:00:00-07:00"
        assert merged.headline == late.headline
        assert merged.identifier == late.identifier
        assert merged.parameters == late.parameters


def _placed(distances_km: dict[str, float | None]) -> StageContext:
    return StageContext(now=NOW, distances_km=distances_km)


def _late_valley() -> CAPAlert:
    return _valley(
        ends="2026-12-05T13:00:00-07:00", vtec=VTEC_BOI.format(end="261205T2000Z")
    )


def test_the_segment_for_the_position_supplies_the_content_not_the_last_to_end():
    # The case from #463: the position's own segment ends 8 hours before the
    # one for the zones to the east.
    here, east = _highlands(), _late_valley()
    ctx = _placed({here.identifier: 0.0, east.identifier: 42.0})
    for order in ([here, east], [east, here]):
        (merged,) = merge_nws_segments(order, ctx)
        assert merged.description == here.description
        assert merged.headline == here.headline
        assert merged.ends == here.ends
        assert merged.parameters == here.parameters
        assert "2 to 4 inches" not in merged.description


def test_an_alert_that_is_only_nearby_takes_the_nearest_segment():
    near, far = _highlands(), _late_valley()
    ctx = _placed({near.identifier: 12.5, far.identifier: 80.0})
    (merged,) = merge_nws_segments([far, near], ctx)
    assert merged.description == near.description


def test_segments_equally_near_fall_back_to_the_last_to_end():
    # Both cover the position, as within the matching tolerance of a border.
    here, also_here = _highlands(), _late_valley()
    ctx = _placed({here.identifier: 0.0, also_here.identifier: 0.0})
    (merged,) = merge_nws_segments([here, also_here], ctx)
    assert merged.identifier == also_here.identifier


def test_a_segment_that_could_not_be_measured_ranks_after_one_that_could():
    measured, unmeasured = _highlands(), _late_valley()
    ctx = _placed({measured.identifier: 150.0, unmeasured.identifier: None})
    (merged,) = merge_nws_segments([unmeasured, measured], ctx)
    assert merged.identifier == measured.identifier


def test_a_segment_the_placement_does_not_name_counts_as_unmeasured():
    measured, unnamed = _highlands(), _late_valley()
    (merged,) = merge_nws_segments(
        [unnamed, measured], _placed({measured.identifier: 150.0})
    )
    assert merged.identifier == measured.identifier
    assert "distance_km" not in merged.segments[1]


def test_segments_none_of_which_could_be_measured_fall_back_to_the_last_to_end():
    one, other = _highlands(), _late_valley()
    ctx = _placed({one.identifier: None, other.identifier: None})
    (merged,) = merge_nws_segments([one, other], ctx)
    assert merged.identifier == other.identifier


def test_each_segment_carries_its_distance_where_the_provider_placed_it():
    here, east = _highlands(), _late_valley()
    ctx = _placed({here.identifier: 0.0, east.identifier: 42.0})
    (merged,) = merge_nws_segments([here, east], ctx)
    assert [s.get("distance_km") for s in merged.segments] == [0.0, 42.0]
    # An unmeasured segment has no distance to state.
    ctx = _placed({here.identifier: 0.0, east.identifier: None})
    (merged,) = merge_nws_segments([here, east], ctx)
    assert "distance_km" not in merged.segments[1]


def test_segments_state_no_distance_where_the_service_did_the_matching():
    (merged,) = merge_nws_segments([_highlands(), _valley()], CTX)
    assert all("distance_km" not in s for s in merged.segments)


def test_the_area_and_the_window_span_the_segments_whichever_supplies_the_content():
    here, east = _highlands(), _late_valley()
    ctx = _placed({here.identifier: 0.0, east.identifier: 42.0})
    (merged,) = merge_nws_segments([here, east], ctx)
    assert merged.geocodes["UGC"] == ("IDZ015", "IDZ016")
    assert merged.area_desc == "Southwest Highlands; Western Magic Valley"


def test_a_segment_with_no_end_outlasts_one_with_an_end():
    open_ended = _valley(ends=None, vtec=VTEC_BOI.format(end="000000T0000Z"))
    (merged,) = merge_nws_segments([_highlands(), open_ended], CTX)
    assert merged.ends is None


def test_the_alert_is_live_while_any_segment_is():
    early = _highlands(
        onset="2026-12-04T02:00:00-07:00", expires="2026-12-04T02:00:00-07:00"
    )
    late = _valley(ends="2026-12-05T13:00:00-07:00")
    (merged,) = merge_nws_segments([early, late], CTX)
    assert merged.onset == "2026-12-04T02:00:00-07:00"
    assert merged.expires == "2026-12-04T05:00:00-07:00"


def test_references_are_the_union():
    (merged,) = merge_nws_segments([_highlands(), _valley()], CTX)
    assert merged.references == ("urn:oid:prev.aaa", "urn:oid:prev.bbb")


def _square(x: float) -> dict[str, Any]:
    ring = [[x, 0.0], [x + 1, 0.0], [x + 1, 1.0], [x, 1.0], [x, 0.0]]
    return {"type": "Polygon", "coordinates": [ring]}


def test_segment_polygons_are_kept_together():
    (merged,) = merge_nws_segments(
        [_highlands(geometry=_square(0)), _valley(geometry=_square(5))], CTX
    )
    assert merged.geometry == {
        "type": "MultiPolygon",
        "coordinates": [_square(0)["coordinates"], _square(5)["coordinates"]],
    }


def test_one_polygon_among_segments_is_kept_as_it_is():
    (merged,) = merge_nws_segments([_highlands(), _valley(geometry=_square(5))], CTX)
    assert merged.geometry == _square(5)


def test_a_non_polygon_shape_is_not_blended():
    point = {"type": "Point", "coordinates": [1.0, 2.0]}
    (merged,) = merge_nws_segments(
        [_highlands(geometry=_square(0)), _valley(geometry=point)], CTX
    )
    assert merged.geometry == _square(0)


def test_a_marine_segment_marks_the_merged_alert():
    marine = _parse_feature(
        _feature("ddd", ["PZZ135"], area="Puget Sound", what="Winds 20 to 30 kt.")
    )
    (merged,) = merge_nws_segments([_highlands(), marine], CTX)
    assert merged.is_marine


def test_single_segment_and_other_events_pass_through_in_place():
    other = _parse_feature(
        _feature(
            "eee",
            ["IDZ030"],
            area="Camas Prairie",
            what="Wind.",
            vtec="/O.NEW.KBOI.WI.Y.0007.261204T1200Z-261205T0000Z/",
        )
    )
    alone = _highlands()
    assert merge_nws_segments([alone], CTX) == [alone]
    out = merge_nws_segments([_highlands(), other, _valley()], CTX)
    assert [a.id for a in out] == [alone.id, other.id]
    assert out[1] is other


def test_non_vtec_products_are_left_to_the_reissue_collapse():
    first = _parse_feature(
        _feature(
            "fff", ["IDZ015"], area="Southwest Highlands", what="Smoke.", vtec=None
        )
    )
    second = _parse_feature(
        _feature(
            "ggg", ["IDZ016"], area="Western Magic Valley", what="Smoke.", vtec=None
        )
    )
    assert merge_nws_segments([first, second], CTX) == [first, second]
    assert merge_nws_segments([], CTX) == []


def test_the_merge_runs_before_the_reissue_collapse():
    stages = conventions_for("nws").stages_at("merge")
    assert stages == (merge_nws_segments, collapse_nws_reissues)


def test_the_store_keeps_every_segments_zones():
    # The reported bug, end to end: both segments reach the store, one alert
    # comes out, and it covers both zones.
    alerts = [_highlands(), _valley()]
    for run in conventions_for("nws").stages_at("merge"):
        alerts = run(alerts, CTX)
    store = AlertStore(
        "e", "nws", fire=lambda _event, _data: None, lookup_entity_id=lambda _i: None
    )
    (kept,) = store.process(alerts)
    assert kept.geocodes["UGC"] == ("IDZ015", "IDZ016")
    assert len(kept.segments) == 2


# --- messages that share the id without being segments (2026-12-16 feed) ----

VTEC_CAN = "/O.CAN.KBOI.WW.Y.0019.261204T1200Z-261205T1200Z/"
VTEC_UPG = "/O.UPG.KBOI.WW.Y.0019.261204T1200Z-261205T1200Z/"


def _prairie(**kw: Any) -> CAPAlert:
    return _parse_feature(
        _feature("ccc", ["IDZ030"], area="Camas Prairie", what="Cancelled.", **kw)
    )


def test_a_cancelled_segment_is_left_out_of_the_area_and_the_segments():
    # NWS keeps the CAN message listed for hours beside the segments still in
    # effect. Its zones are no longer under the advisory.
    cancelled = _prairie(vtec=VTEC_CAN, expires="2026-12-03T12:50:00-07:00")
    (merged,) = merge_nws_segments([_highlands(), cancelled, _valley()], CTX)
    assert merged.geocodes["UGC"] == ("IDZ015", "IDZ016")
    assert "Camas Prairie" not in merged.area_desc
    assert [s["identifier"] for s in merged.segments] == [
        _highlands().identifier,
        _valley().identifier,
    ]
    assert merged.expires == _highlands().expires


def test_a_cancelled_segment_never_supplies_the_content():
    # Same end time, and an identifier that sorts after the live segment's:
    # the tie the cancelled text used to be one sort away from winning.
    live = _highlands()
    cancelled = _parse_feature(
        _feature(
            "zzz", ["IDZ030"], area="Camas Prairie", what="Cancelled.", vtec=VTEC_CAN
        )
    )
    assert cancelled.ends == live.ends and cancelled.identifier > live.identifier
    for order in ([live, cancelled], [cancelled, live]):
        assert merge_nws_segments(order, CTX) == [live]


def test_an_upgraded_segment_is_left_out_like_a_cancelled_one():
    live = _highlands()
    assert merge_nws_segments([_prairie(vtec=VTEC_UPG), live], CTX) == [live]


def test_an_event_with_only_cancelled_messages_keeps_them():
    # Nothing else speaks for the event, so it reaches the store and ends
    # there as it did before.
    first = _prairie(vtec=VTEC_CAN)
    second = _parse_feature(
        _feature("ddd", ["IDZ016"], area="Magic Valley", what="Over.", vtec=VTEC_CAN)
    )
    (merged,) = merge_nws_segments([first, second], CTX)
    assert merged.geocodes["UGC"] == ("IDZ016", "IDZ030")
    assert len(merged.segments) == 2


def test_an_earlier_product_a_later_one_covers_is_left_out():
    # One zone, two products a day apart, both listed: the later replaced the
    # earlier, even where the earlier claimed a later end.
    earlier = _highlands(sent="2026-12-02T12:35:00-07:00", ends=None)
    later = _highlands()
    for order in ([earlier, later], [later, earlier]):
        assert merge_nws_segments(order, CTX) == [later]


def test_an_earlier_message_holding_a_zone_of_its_own_is_kept():
    # No later message names its zone, so it still speaks for it. The later
    # product supplies the content all the same.
    earlier = _valley(sent="2026-12-02T12:35:00-07:00", ends=None)
    later = _highlands()
    (merged,) = merge_nws_segments([earlier, later], CTX)
    assert merged.geocodes["UGC"] == ("IDZ015", "IDZ016")
    assert merged.identifier == later.identifier
    assert merged.ends == later.ends


def _earlier_prairie() -> CAPAlert:
    # The prairie's message from the product before: its own identifier, a day
    # earlier, still listed.
    return _parse_feature(
        _feature(
            "bbb",
            ["IDZ030"],
            area="Camas Prairie",
            what="2 to 4 inches.",
            sent="2026-12-02T12:35:00-07:00",
        )
    )


def test_a_zone_a_later_product_cancels_leaves_the_earlier_message_with_it():
    # Both products listed: the earlier one named the prairie, and the later one
    # cancels it there while running on in the highlands. The cancellation is
    # the later word for the prairie, so the earlier message is replaced.
    earlier, cancelled, live = _earlier_prairie(), _prairie(vtec=VTEC_CAN), _highlands()
    for order in ([earlier, cancelled, live], [live, cancelled, earlier]):
        assert merge_nws_segments(order, CTX) == [live]


def test_an_event_a_later_product_cancels_everywhere_ends_with_the_cancellation():
    # The later product cancels the only zone the earlier one named. Nothing
    # live speaks for the event, so the cancellation reaches the store.
    earlier, cancelled = _earlier_prairie(), _prairie(vtec=VTEC_CAN)
    for order in ([earlier, cancelled], [cancelled, earlier]):
        assert merge_nws_segments(order, CTX) == [cancelled]


def test_an_upgrade_replaces_an_earlier_message_for_its_zone():
    earlier, upgraded, live = _earlier_prairie(), _prairie(vtec=VTEC_UPG), _highlands()
    assert merge_nws_segments([earlier, upgraded, live], CTX) == [live]
