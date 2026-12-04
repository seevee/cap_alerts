"""NWS alerts listed past ``expires`` while their follow-up is due (issue #470).

NWS keeps a product on ``/alerts/active`` past its ``expires`` until the
office's next product lands, and drops it at ``ends`` even when ``expires``
is later. Measured on the live feed 2026-12-01: a San Francisco Coastal Flood
Advisory expired 19:00Z and its EXT arrived 19:17Z; a KLOX Small Craft
Advisory segment with ``ends`` 20:00Z and ``expires`` 00:30Z left the feed at
20:00Z; Alaska marine products that cannot be replaced stay listed until
``ends``, up to 78 h past ``expires``.

The grace covers a listed alert only. In the same 24 h, 189 alerts with no
``ends`` left the feed exactly at ``expires``; holding an absent alert through
the grace would have kept every one of them on screen, stale, for hours.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from custom_components.cap_alerts.const import (
    EVENT_INCIDENT_CREATED,
    EVENT_INCIDENT_REMOVED,
)
from custom_components.cap_alerts.conventions import (
    SourceConventions,
    conventions_for,
    retirement_time,
)
from custom_components.cap_alerts.normalize import normalize_alerts
from custom_components.cap_alerts.providers.nws_conventions import NWS_EXPIRES_GRACE
from custom_components.cap_alerts.store import AlertStore

T0 = datetime(2026, 12, 1, 19, 0, tzinfo=UTC)  # the product's expires


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _nws(alert_factory, **kw):
    base = {
        "id": "sf-coastal-flood",
        "provider": "nws",
        "identifier": "urn:oid:1",
        "event": "Coastal Flood Advisory",
        "msg_type": "Alert",
        "expires": _iso(T0),
        "ends": _iso(T0 + timedelta(hours=21)),
    }
    base.update(kw)
    return alert_factory(**base)


def _store() -> tuple[AlertStore, MagicMock]:
    fire = MagicMock()
    return AlertStore("e", "nws", fire=fire, lookup_entity_id=lambda _i: None), fire


def _events(fire: MagicMock) -> list[str]:
    return [c.args[0] for c in fire.call_args_list]


# ---------------------------------------------------------------------------
# retirement_time
# ---------------------------------------------------------------------------


def test_a_row_without_grace_retires_at_expires(alert_factory):
    alert = _nws(alert_factory)
    assert retirement_time(alert, SourceConventions()) == T0


def test_the_nws_row_adds_the_grace(alert_factory):
    alert = _nws(alert_factory)
    assert retirement_time(alert, conventions_for("nws")) == T0 + NWS_EXPIRES_GRACE


def test_ends_inside_the_grace_wins(alert_factory):
    alert = _nws(alert_factory, ends=_iso(T0 + timedelta(minutes=10)))
    assert retirement_time(alert, conventions_for("nws")) == T0 + timedelta(minutes=10)


def test_ends_before_expires_wins_outright(alert_factory):
    """KLOX SC.Y.0168: ``ends`` 20:00Z, ``expires`` 00:30Z, gone at 20:00Z."""
    ends = T0 + timedelta(hours=1)
    alert = _nws(
        alert_factory,
        expires=_iso(T0 + timedelta(hours=5, minutes=30)),
        ends=_iso(ends),
    )
    assert retirement_time(alert, conventions_for("nws")) == ends


def test_without_ends_the_grace_is_uncapped(alert_factory):
    """A restored record keeps no ``ends``; the first fetch brings it back."""
    alert = _nws(alert_factory, ends=None)
    assert retirement_time(alert, conventions_for("nws")) == T0 + NWS_EXPIRES_GRACE


@pytest.mark.parametrize(
    "expires",
    [
        "9999-12-31T18:00:00+00:00",
        "9999-12-31T23:00:00+00:00",
        "9999-12-31T18:00:00-05:00",
        "9999-12-31T23:59:59-12:00",
    ],
)
def test_an_expires_the_grace_would_carry_past_the_last_date_stands(
    alert_factory, expires
):
    """Issue #483: the sum overflowed and one such record failed the poll."""
    alert = _nws(alert_factory, expires=expires, ends=None)
    assert retirement_time(alert, conventions_for("nws")) == datetime.fromisoformat(
        expires
    )


def test_the_last_expires_the_grace_still_fits_gets_it(alert_factory):
    alert = _nws(alert_factory, expires="9999-12-31T17:59:59+00:00", ends=None)
    assert retirement_time(alert, conventions_for("nws")) == datetime(
        9999, 12, 31, 23, 59, 59, tzinfo=UTC
    )


def test_ends_still_caps_an_expires_too_late_for_the_grace(alert_factory):
    ends = T0 + timedelta(hours=1)
    alert = _nws(alert_factory, expires="9999-12-31T23:00:00+00:00", ends=_iso(ends))
    assert retirement_time(alert, conventions_for("nws")) == ends


def test_a_record_with_such_an_expires_normalizes(alert_factory):
    [alert] = normalize_alerts(
        [_nws(alert_factory, expires="9999-12-31T23:00:00+00:00", ends=None)]
    )
    assert alert.phase == "new"


@pytest.mark.parametrize("action", ["UPG", "CAN"])
def test_a_message_that_ends_its_event_gets_no_grace(alert_factory, action):
    # Measured 2026-12-01: four upgraded Gale Watches stayed listed for about
    # a day past an ``expires`` 16 minutes after they were sent.
    vtec = f"/O.{action}.KEKA.GL.A.0012.261202T0600Z-261203T0000Z/"
    alert = _nws(alert_factory, parameters={"VTEC": [vtec]})
    assert retirement_time(alert, conventions_for("nws")) == T0


@pytest.mark.parametrize("action", ["NEW", "CON", "EXT", "EXA", "EXB", "COR", "EXP"])
def test_every_other_action_keeps_the_grace(alert_factory, action):
    vtec = f"/O.{action}.KEKA.GL.A.0012.261202T0600Z-261203T0000Z/"
    alert = _nws(alert_factory, parameters={"VTEC": [vtec]}, ends=None)
    assert retirement_time(alert, conventions_for("nws")) == T0 + NWS_EXPIRES_GRACE


def test_a_non_vtec_product_keeps_the_grace(alert_factory):
    alert = _nws(alert_factory, parameters={"AWIPSidentifier": ["SPSMTR"]}, ends=None)
    assert retirement_time(alert, conventions_for("nws")) == T0 + NWS_EXPIRES_GRACE


def test_the_exemption_is_read_only_where_a_grace_is_set(alert_factory):
    row = SourceConventions(grace_exempt=lambda _a: True)
    assert retirement_time(_nws(alert_factory), row) == T0


def test_no_expires_means_no_retirement_time(alert_factory):
    """Retention without an expiry stays the absence rule's business."""
    alert = _nws(alert_factory, expires="")
    assert retirement_time(alert, conventions_for("nws")) is None


# ---------------------------------------------------------------------------
# phase
# ---------------------------------------------------------------------------


def test_a_lapsed_product_inside_the_grace_is_still_live(alert_factory, freezer):
    freezer.move_to(T0 + timedelta(minutes=17))
    [alert] = normalize_alerts([_nws(alert_factory)])
    assert alert.phase == "new"


def test_an_upgraded_watch_listed_past_expires_is_expired(alert_factory, freezer):
    freezer.move_to(T0 + timedelta(minutes=17))
    vtec = "/O.UPG.KEKA.GL.A.0012.261202T0600Z-261203T0000Z/"
    [alert] = normalize_alerts([_nws(alert_factory, parameters={"VTEC": [vtec]})])
    assert alert.phase == "expired"


def test_past_the_grace_it_expires(alert_factory, freezer):
    """The Alaska backlog: listed until ``ends``, long past any follow-up."""
    freezer.move_to(T0 + NWS_EXPIRES_GRACE + timedelta(minutes=1))
    [alert] = normalize_alerts([_nws(alert_factory)])
    assert alert.phase == "expired"


def test_past_ends_before_expires_it_expires(alert_factory, freezer):
    freezer.move_to(T0 + timedelta(hours=1, minutes=1))
    [alert] = normalize_alerts(
        [
            _nws(
                alert_factory,
                expires=_iso(T0 + timedelta(hours=5)),
                ends=_iso(T0 + timedelta(hours=1)),
            )
        ]
    )
    assert alert.phase == "expired"


def test_other_sources_still_retire_at_expires(alert_factory, freezer):
    """ECCC publishes ``ends`` too; #470 changes NWS only."""
    freezer.move_to(T0 + timedelta(minutes=1))
    [alert] = normalize_alerts([_nws(alert_factory, provider="eccc")])
    assert alert.phase == "expired"


# ---------------------------------------------------------------------------
# store: the flap #470 is about
# ---------------------------------------------------------------------------


def test_a_late_follow_up_updates_instead_of_flapping(alert_factory, freezer):
    """San Francisco, 2026-12-01: expires 19:00Z, EXT sent 19:17Z."""
    store, fire = _store()
    freezer.move_to(T0 - timedelta(minutes=5))
    store.process(normalize_alerts([_nws(alert_factory)]))
    assert _events(fire) == [EVENT_INCIDENT_CREATED]

    for minutes in (5, 10, 15):  # still listed, follow-up not out yet
        freezer.move_to(T0 + timedelta(minutes=minutes))
        store.process(normalize_alerts([_nws(alert_factory)]))
    assert _events(fire) == [EVENT_INCIDENT_CREATED]

    freezer.move_to(T0 + timedelta(minutes=20))
    follow_up = _nws(
        alert_factory,
        identifier="urn:oid:2",
        msg_type="Update",
        references=("urn:oid:1",),
        expires=_iso(T0 + timedelta(hours=17)),
    )
    store.process(normalize_alerts([follow_up]))
    assert EVENT_INCIDENT_REMOVED not in _events(fire)
    assert _events(fire).count(EVENT_INCIDENT_CREATED) == 1


@pytest.mark.parametrize("minutes", [202, 336])
def test_the_latest_follow_ups_measured_still_update(alert_factory, freezer, minutes):
    """New Orleans Dense Fog Advisory (202 min) and San Diego Small Craft (336)."""
    store, fire = _store()
    freezer.move_to(T0 - timedelta(minutes=5))
    store.process(normalize_alerts([_nws(alert_factory)]))

    freezer.move_to(T0 + timedelta(minutes=minutes - 5))  # still listed
    store.process(normalize_alerts([_nws(alert_factory)]))

    freezer.move_to(T0 + timedelta(minutes=minutes))
    follow_up = _nws(
        alert_factory,
        identifier="urn:oid:2",
        msg_type="Update",
        references=("urn:oid:1",),
        expires=_iso(T0 + timedelta(hours=17)),
    )
    store.process(normalize_alerts([follow_up]))
    assert _events(fire).count(EVENT_INCIDENT_CREATED) == 1
    assert EVENT_INCIDENT_REMOVED not in _events(fire)


def test_an_absent_alert_still_ends_at_expires(alert_factory, freezer):
    """The grace is for a listed alert. One that left the feed gets none.

    Most alerts end by leaving the feed at ``expires``. Holding those through
    the grace would show each one stale for hours.
    """
    store, fire = _store()
    freezer.move_to(T0 - timedelta(minutes=5))
    store.process(normalize_alerts([_nws(alert_factory, ends="")]))

    freezer.move_to(T0 - timedelta(minutes=1))  # absent before expires: held
    assert [a.id for a in store.process([])] == ["sf-coastal-flood"]
    assert EVENT_INCIDENT_REMOVED not in _events(fire)

    freezer.move_to(T0 + timedelta(minutes=4))  # absent past expires: ended
    assert store.process([]) == []
    removed = [c for c in fire.call_args_list if c.args[0] == EVENT_INCIDENT_REMOVED]
    assert len(removed) == 1
    assert removed[0].args[1]["phase"] == "expired"


def test_a_listed_alert_that_then_leaves_ends_at_once(alert_factory, freezer):
    """Listed into the grace, then dropped by NWS: removed on that poll."""
    store, fire = _store()
    freezer.move_to(T0 - timedelta(minutes=5))
    store.process(normalize_alerts([_nws(alert_factory)]))
    freezer.move_to(T0 + timedelta(minutes=30))
    store.process(normalize_alerts([_nws(alert_factory)]))
    assert EVENT_INCIDENT_REMOVED not in _events(fire)

    freezer.move_to(T0 + timedelta(minutes=35))
    assert store.process([]) == []
    assert _events(fire).count(EVENT_INCIDENT_REMOVED) == 1
