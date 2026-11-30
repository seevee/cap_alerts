"""NWS VTEC identity across an event's life.

Once an event is in progress NWS writes the VTEC begin time as
``000000T0000Z``. On the live feed (2026-11-30) KMTR.SC.Y.0144 went NEW
``261129T1200Z`` (11-28 02:38) → CON ``000000T0000Z`` (11-29 09:11). The event
tuple is unchanged, so the alert id must be too.
"""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.cap_alerts.providers import nws as _nws_mod

NWSProvider = _nws_mod.NWSProvider

CONFIG = {"zone_id": "CAZ332"}


def _feature(
    vtec: str, *, msg_type: str = "Alert", serial: str = "1"
) -> dict[str, Any]:
    return {
        "properties": {
            "id": f"https://api.weather.gov/alerts/urn:oid:2.49.0.1.840.0.test.{serial}",
            "event": "Flood Watch",
            "messageType": msg_type,
            "severity": "Severe",
            "expires": "2099-01-01T00:00:00+00:00",
            "geocode": {"UGC": ["CAZ332"]},
            "parameters": {"VTEC": [vtec]},
        }
    }


def _collection(*features: dict[str, Any]) -> dict[str, Any]:
    return {"type": "FeatureCollection", "features": list(features)}


class _Pages:
    def __init__(self, active: dict[str, Any], cancel: dict[str, Any] | None = None):
        self.active = active
        self.cancel = cancel or _collection()

    async def __call__(self, _session, url: str, *, user_agent: str | None = None):
        return self.cancel if "message_type=cancel" in url else self.active


async def _fetch(provider, pages, monkeypatch):
    monkeypatch.setattr(provider, "_fetch_page", pages)
    return await provider.async_fetch(None, CONFIG, {})


NEW = "/O.NEW.KHNX.FA.A.0004.261201T0900Z-261202T1200Z/"
CON_IN_PROGRESS = "/O.CON.KHNX.FA.A.0004.000000T0000Z-261202T1200Z/"
CAN_IN_PROGRESS = "/O.CAN.KHNX.FA.A.0004.000000T0000Z-261202T1200Z/"


def test_id_survives_the_event_starting():
    """NEW before onset and CON after it are one event, so one id."""
    before = _nws_mod._parse_feature(_feature(NEW))
    after = _nws_mod._parse_feature(_feature(CON_IN_PROGRESS, msg_type="Update"))
    assert before.id == after.id


@pytest.mark.asyncio
async def test_cancellation_after_onset_ends_the_tracked_alert(monkeypatch):
    """The first post-onset product is the CAN: it must still match."""
    provider = NWSProvider()
    await _fetch(provider, _Pages(_collection(_feature(NEW))), monkeypatch)

    pages = _Pages(
        _collection(),
        cancel=_collection(_feature(CAN_IN_PROGRESS, msg_type="Cancel", serial="2")),
    )
    alerts = await _fetch(provider, pages, monkeypatch)

    assert [a.msg_type for a in alerts] == ["Cancel"]
