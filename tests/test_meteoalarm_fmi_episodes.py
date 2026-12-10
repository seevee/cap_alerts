"""FMI episode merge: a warning split at the window edge (#98).

FMI's shape differs from MeteoFrance's in two ways these tests pin down. It
packs every warned region into ONE ``<area>`` block (N ``EMMA_ID`` geocodes and
an ``areaDesc`` naming all N), so a per-area-block explode would leave an alert
scoped to the whole set; and it does not publish one bulletin per calendar day,
so a calendar-day collapse would silently drop one of two same-day advisories.

Payloads are built rather than kept as JSON fixtures, matching
``test_meteoalarm_episodes``: the shapes differ from one another by a window or
a region, and a builder keeps that difference legible.

Every test injects ``now`` — the merge drops warnings whose window has closed,
so without injection these would pass or fail depending on the run date.
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

from custom_components.cap_alerts.providers import meteoalarm

FMI = "cap@fmi.fi"
MF = "vigilance@meteo.fr"
DWD = "dwd@dwd.de"

YELLOW = "2; yellow; Moderate"
WILDFIRE = "8; forest fire"
WIND = "1; wind"

# EMMA_ID → the name FMI publishes for it, in ``areaDesc`` order.
NAMES = {
    "FI020": "Ahvenanmaa",
    "FI032": "Päijät-Häme",
    "FI034": "Kanta-Häme",
    "FI036": "Kymenlaakso",
    "FI043": "Etelä-Karjala",
    "FI809": "Perämeren pohjoisosa",
    "FR101": "Paris",
    "DE100": "Berlin",
}


def _warning(
    *,
    onset: str,
    expires: str,
    regions: tuple[str, ...],
    event: str = "Maastopalovaroitus",
    awareness_type: str = WILDFIRE,
    level: str = YELLOW,
    sender: str = FMI,
    scheme: str = "EMMA_ID",
    split_areas: bool = False,
    sent: str = "",
    uid: str = "",
) -> dict:
    """One warning message.

    Defaults to the FMI shape: a single ``<area>`` block carrying every region
    code and an ``areaDesc`` naming each of them in geocode order.
    ``split_areas`` gives the MeteoFrance shape instead — one block per region,
    each with its own name and code.
    """
    groups = tuple((code,) for code in regions) if split_areas else (regions,)
    sent = sent or f"{onset[:10]}T05:05:23+03:00"
    uid = uid or f"{onset[:16]}-{regions[0]}"
    return {
        "uuid": f"uuid-{uid}",
        "alert": {
            "identifier": f"2.49.0.0.246.0.FI.{uid}",
            "sender": sender,
            "sent": sent,
            "status": "Actual",
            "msgType": "Alert",
            "scope": "Public",
            "info": [
                {
                    "language": "fi-FI",
                    "category": ["Met"],
                    "event": event,
                    "severity": "Moderate",
                    "urgency": "Future",
                    "certainty": "Likely",
                    "onset": onset,
                    "expires": expires,
                    "headline": f"{event} {onset[:10]}",
                    "description": f"Varoitus {onset[:10]}.",
                    "parameter": [
                        {"valueName": "awareness_level", "value": level},
                        {"valueName": "awareness_type", "value": awareness_type},
                    ],
                    "area": [
                        {
                            "areaDesc": ", ".join(NAMES[c] for c in group),
                            "geocode": [
                                {"valueName": scheme, "value": c} for c in group
                            ],
                        }
                        for group in groups
                    ],
                }
            ],
        },
    }


class _Resp:
    def __init__(self, body: str):
        self._body = body
        self.status = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return json.loads(self._body)

    async def read(self):
        return self._body.encode()


class _Session:
    def __init__(self, payload: dict):
        self._body = json.dumps(payload)

    def get(self, url: str, **_kwargs: object):
        return _Resp(self._body)


async def _fetch(*warnings, regions=None, now):
    """Run the real provider over a built payload."""
    config = {"country": "FI"}
    if regions is not None:
        config["regions"] = regions
    return await meteoalarm.MeteoAlarmProvider().async_fetch(
        _Session({"warnings": list(warnings)}),
        config=config,
        options={"language": "fi"},
        now=now,
    )


async def _poll(provider, *warnings, now):
    """One poll of a provider that is kept across polls, as an entry keeps it."""
    return await provider.async_fetch(
        _Session({"warnings": list(warnings)}),
        config={"country": "FI", "regions": ["FI809"]},
        options={"language": "fi"},
        now=now,
    )


# --- the reported case: a warning split at midnight -----------------------

# 22:00 Finnish time on 08-04: the evening message is in effect and the one
# taking over at midnight is already published.
MIDNIGHT_NOW = datetime(2026, 8, 4, 19, tzinfo=timezone.utc)


def _midnight_pair() -> tuple[dict, dict]:
    """The reporter's shape: a window ending exactly where the next begins.

    Taken from the sampled wildfire chain, where the footprint also grows from
    one message to the next — so the region that appears in both must merge
    while the one that only appears in the first must not be widened.
    """
    return (
        _warning(
            onset="2026-08-04T20:29:00+03:00",
            expires="2026-08-05T00:00:00+03:00",
            regions=("FI043", "FI036"),
        ),
        _warning(
            onset="2026-08-05T00:00:00+03:00",
            expires="2026-08-06T00:00:00+03:00",
            regions=("FI036",),
        ),
    )


async def test_midnight_split_merges_per_region():
    first, second = _midnight_pair()
    alerts = await _fetch(first, second, regions=["FI036", "FI043"], now=MIDNIGHT_NOW)

    by_region = {a.area_desc: a for a in alerts}
    assert set(by_region) == {"Kymenlaakso", "Etelä-Karjala"}

    # The region carried by both messages is ONE entity spanning both windows.
    spanning = by_region["Kymenlaakso"]
    assert spanning.onset == "2026-08-04T20:29:00+03:00"
    assert spanning.expires == "2026-08-06T00:00:00+03:00"
    assert [d["date"] for d in spanning.episode_days] == ["2026-08-04", "2026-08-05"]

    # The region only the first message covers keeps its own window.
    ending = by_region["Etelä-Karjala"]
    assert ending.expires == "2026-08-05T00:00:00+03:00"
    assert ending.episode_days == ()


async def test_midnight_split_id_survives_the_handover():
    # The defect #98 reports: the id rolled over when the first message expired,
    # so the entity a dashboard referenced was replaced by a new one. The merged
    # id carries no window component, so the message still live after midnight
    # mints the id the pair had before it.
    first, second = _midnight_pair()
    both = await _fetch(first, second, regions=["FI036"], now=MIDNIGHT_NOW)
    after = await _fetch(
        first,
        second,
        regions=["FI036"],
        now=datetime(2026, 8, 5, 6, tzinfo=timezone.utc),
    )
    assert [a.id for a in both] == [a.id for a in after]

    from custom_components.cap_alerts.conventions import episode_id

    assert both[0].id == episode_id(FMI, "8", ["FI036"], "", fallback="unused")


# --- what a calendar-day rule would get wrong -----------------------------


async def test_two_same_day_advisories_stay_two_entities():
    # Sampled live: two FI809 wind advisories an hour apart on one day, both
    # live. A calendar-day collapse keeps one and drops the other — and its
    # (severity, sent) tie-break cannot even choose, because FMI stamps a whole
    # batch with a single ``sent``, which is why both carry one here.
    batch_sent = "2026-08-06T05:05:23+03:00"
    alerts = await _fetch(
        _warning(
            onset="2026-08-06T09:00:00+03:00",
            expires="2026-08-06T21:00:00+03:00",
            regions=("FI809",),
            event="Kova tuuli merialueella",
            awareness_type=WIND,
            sent=batch_sent,
            uid="wind-day",
        ),
        _warning(
            onset="2026-08-06T22:00:00+03:00",
            expires="2026-08-07T00:00:00+03:00",
            regions=("FI809",),
            event="Kova tuuli merialueella",
            awareness_type=WIND,
            sent=batch_sent,
            uid="wind-night",
        ),
        regions=["FI809"],
        now=datetime(2026, 8, 6, 9, tzinfo=timezone.utc),
    )
    assert len(alerts) == 2
    assert [(a.onset, a.expires) for a in alerts] == [
        ("2026-08-06T09:00:00+03:00", "2026-08-06T21:00:00+03:00"),
        ("2026-08-06T22:00:00+03:00", "2026-08-07T00:00:00+03:00"),
    ]
    # Distinct ids, or the alert store would keep only one of them.
    assert len({a.id for a in alerts}) == 2
    assert all(a.episode_days == () for a in alerts)


async def test_three_same_day_runs_mint_three_distinct_ids():
    # Three disjoint windows on one day for one region and phenomenon. The
    # first run takes the window-free id; the later two re-add their opening
    # window at the dialect's own granularity. A day-truncated tie-break — the
    # MeteoFrance rule — would give the second and third the same id, and the
    # alert store, keying by id, would silently drop one live advisory.
    batch_sent = "2026-08-06T05:05:23+03:00"
    windows = [
        ("2026-08-06T08:00:00+03:00", "2026-08-06T10:00:00+03:00"),
        ("2026-08-06T12:00:00+03:00", "2026-08-06T14:00:00+03:00"),
        ("2026-08-06T16:00:00+03:00", "2026-08-06T18:00:00+03:00"),
    ]
    alerts = await _fetch(
        *(
            _warning(
                onset=onset,
                expires=expires,
                regions=("FI809",),
                event="Kova tuuli merialueella",
                awareness_type=WIND,
                sent=batch_sent,
                uid=f"wind-{i}",
            )
            for i, (onset, expires) in enumerate(windows)
        ),
        regions=["FI809"],
        now=datetime(2026, 8, 6, 4, tzinfo=timezone.utc),
    )
    assert [(a.onset, a.expires) for a in alerts] == windows
    assert len({a.id for a in alerts}) == 3


async def test_a_real_window_gap_stays_two_entities():
    # The one lapse in the sampled wildfire chain: a message ending at midnight
    # and the next starting five hours later. Contiguity is the rule, so this
    # does not merge even though the two are a day apart.
    alerts = await _fetch(
        _warning(
            onset="2026-08-05T20:31:00+03:00",
            expires="2026-08-06T00:00:00+03:00",
            regions=("FI036",),
        ),
        _warning(
            onset="2026-08-06T05:05:00+03:00",
            expires="2026-08-07T03:00:00+03:00",
            regions=("FI036",),
        ),
        regions=["FI036"],
        now=datetime(2026, 8, 5, 19, tzinfo=timezone.utc),
    )
    assert len(alerts) == 2
    assert len({a.id for a in alerts}) == 2


# --- the explode, on FMI's one-block-many-codes shape ---------------------


async def test_explode_scopes_a_single_block_to_one_region():
    # FMI packs every region into one <area>, so a per-block explode would
    # leave this alert named "Ahvenanmaa, Kymenlaakso" and scoped to both codes.
    alerts = await _fetch(
        _warning(
            onset="2026-08-04T20:29:00+03:00",
            expires="2026-08-05T00:00:00+03:00",
            regions=("FI020", "FI036"),
        ),
        regions=["FI036"],
        now=MIDNIGHT_NOW,
    )
    (only,) = alerts
    assert only.area_desc == "Kymenlaakso"
    assert only.geocodes["EMMA_ID"] == ("FI036",)


async def test_explode_names_match_the_picker_labels():
    # The names an exploded entity can carry are exactly the picker's labels,
    # because both come from the same resolver — that equivalence is what the
    # regions_for seam buys, so it is worth asserting rather than assuming.
    warning = _warning(
        onset="2026-08-04T20:29:00+03:00",
        expires="2026-08-05T00:00:00+03:00",
        regions=("FI020", "FI036", "FI043"),
    )
    info = warning["alert"]["info"][0]
    labels = dict(meteoalarm._region_pairs(info))
    alerts = await _fetch(
        warning, regions=["FI020", "FI036", "FI043"], now=MIDNIGHT_NOW
    )
    assert {a.area_desc for a in alerts} == set(labels.values())


# --- country-wide mode (documented limitation) ----------------------------


async def test_country_wide_keeps_the_whole_set_and_still_splits():
    # No configured scope to explode against, so each message keeps its full
    # region set and the key is the set. A stable footprint still merges; a
    # footprint that grows between messages splits the episode. Known
    # limitation, kept because exploding every region here would turn a country
    # feed into one entity per region.
    stable = await _fetch(
        _warning(
            onset="2026-08-04T20:29:00+03:00",
            expires="2026-08-05T00:00:00+03:00",
            regions=("FI043", "FI036"),
        ),
        _warning(
            onset="2026-08-05T00:00:00+03:00",
            expires="2026-08-06T00:00:00+03:00",
            regions=("FI043", "FI036"),
            uid="stable-second",
        ),
        now=MIDNIGHT_NOW,
    )
    assert len(stable) == 1
    assert stable[0].area_desc == "Etelä-Karjala, Kymenlaakso"
    assert stable[0].expires == "2026-08-06T00:00:00+03:00"

    churned = await _fetch(*_midnight_pair(), now=MIDNIGHT_NOW)
    assert len(churned) == 2


# --- other senders in the same batch --------------------------------------


async def test_other_senders_are_untouched_by_the_fmi_dialect():
    # Both dialects declare stages, so each runs over the whole batch and has
    # to leave the other's alerts — and an unregistered sender's — alone.
    french = [
        _warning(
            onset=f"2026-08-0{day}T00:00:00+02:00",
            expires=f"2026-08-0{day + 1}T00:00:00+02:00",
            regions=("FR101",),
            sender=MF,
            scheme="NUTS3",
            split_areas=True,
            event="Vigilance jaune canicule",
            awareness_type="5; Extreme high temperature",
            uid=f"fr-{day}",
        )
        for day in (4, 5)
    ]
    german = [
        _warning(
            onset=f"2026-08-0{day}T00:00:00+02:00",
            expires=f"2026-08-0{day + 1}T00:00:00+02:00",
            regions=("DE100",),
            sender=DWD,
            event="STURMBOEEN",
            uid=f"de-{day}",
        )
        for day in (4, 5)
    ]
    alerts = await _fetch(*_midnight_pair(), *french, *german, now=MIDNIGHT_NOW)

    by_sender: dict[str, list] = {}
    for alert in alerts:
        by_sender.setdefault(alert.sender, []).append(alert)

    # MeteoFrance still merges on its own rule: two forecast days, one entity.
    (episode,) = by_sender[MF]
    assert [d["date"] for d in episode.episode_days] == ["2026-08-04", "2026-08-05"]

    # The unregistered sender declares nothing, so both messages survive with
    # their per-message identifier hash for an id.
    assert len(by_sender[DWD]) == 2
    for alert in by_sender[DWD]:
        assert alert.episode_days == ()
        assert alert.id == hashlib.sha256(alert.identifier.encode()).hexdigest()[:12]

    # And FMI's own pair merged, country-wide, into one per footprint.
    assert len(by_sender[FMI]) == 2


# --- a run keeps the id it was first listed under (#496) -------------------


def _wind(onset: str, expires: str, uid: str) -> dict:
    """One FI809 wind advisory on 2026-08-06, windows in Finnish local time."""
    return _warning(
        onset=f"2026-08-06T{onset}:00+03:00",
        expires=f"2026-08-06T{expires}:00+03:00",
        regions=("FI809",),
        event="Kova tuuli merialueella",
        awareness_type=WIND,
        sent="2026-08-06T05:05:23+03:00",
        uid=uid,
    )


def _local(hour: int, minute: int = 0) -> datetime:
    """A poll time on 2026-08-06, given in Finnish local time (UTC+3)."""
    return datetime(2026, 8, 6, hour - 3, minute, tzinfo=timezone.utc)


MORNING = _wind("09:00", "12:00", "morning")
AFTERNOON = _wind("13:00", "15:00", "afternoon")
LATE_AFTERNOON = _wind("15:00", "18:00", "late-afternoon")
EVENING = _wind("19:00", "21:00", "evening")


async def test_second_run_keeps_its_id_when_the_first_finishes():
    # The issue's case. Both runs are listed at 10:00; at 12:00 the first has
    # finished, and the second used to take over its id an hour before its own
    # start, leaving the id it had been tracked under absent.
    provider = meteoalarm.MeteoAlarmProvider()
    first, second = await _poll(provider, MORNING, AFTERNOON, now=_local(10))
    assert first.id != second.id

    # Whether the feed still lists the finished message or has withdrawn it.
    (still_listed,) = await _poll(provider, MORNING, AFTERNOON, now=_local(12))
    (withdrawn,) = await _poll(provider, AFTERNOON, now=_local(13))
    assert still_listed.id == withdrawn.id == second.id
    assert (withdrawn.onset, withdrawn.expires) == (second.onset, second.expires)


async def test_chained_later_run_keeps_its_id_as_messages_finish():
    # The second run is itself a chain. Its tie-breaker window is its first
    # message's, so no id derived from one poll survives that message ending.
    provider = meteoalarm.MeteoAlarmProvider()
    feed = (MORNING, AFTERNOON, LATE_AFTERNOON)
    _, chain = await _poll(provider, *feed, now=_local(10))
    assert len(chain.episode_days) == 2

    (after_first_run,) = await _poll(provider, *feed, now=_local(13))
    (after_first_message,) = await _poll(provider, *feed, now=_local(15))
    assert after_first_run.id == after_first_message.id == chain.id
    assert after_first_message.onset == "2026-08-06T15:00:00+03:00"


async def test_new_run_does_not_inherit_a_finished_runs_id():
    # A run first listed in the poll that drops a finished one. Given the
    # finished run's id, the store would see one warning change into another:
    # no ending for the first, no arrival for the second.
    provider = meteoalarm.MeteoAlarmProvider()
    (morning,) = await _poll(provider, MORNING, now=_local(11))
    (evening,) = await _poll(provider, MORNING, EVENING, now=_local(12))
    assert evening.id != morning.id

    # And it keeps the id it was given once the finished run is forgotten.
    (later,) = await _poll(provider, EVENING, now=_local(12, 10))
    (much_later,) = await _poll(provider, EVENING, now=_local(20))
    assert later.id == much_later.id == evening.id


async def test_finished_run_is_forgotten_through_quiet_polls():
    # Polls that list nothing still pass the time. A warning issued after a
    # quiet spell is minted as on a first poll, so its id does not depend on
    # what the provider happened to see before, or on a restart in between.
    provider = meteoalarm.MeteoAlarmProvider()
    (morning,) = await _poll(provider, MORNING, now=_local(11))
    assert await _poll(provider, now=_local(12)) == []
    assert await _poll(provider, now=_local(12, 10)) == []
    (evening,) = await _poll(provider, EVENING, now=_local(16))
    assert evening.id == morning.id


async def test_run_absent_for_one_poll_returns_under_its_id():
    # A feed gap is not an ending. The claim is kept until the run's window
    # closes, so the run comes back as the warning it was.
    provider = meteoalarm.MeteoAlarmProvider()
    _, afternoon = await _poll(provider, MORNING, AFTERNOON, now=_local(10))
    (only_morning,) = await _poll(provider, MORNING, now=_local(10, 10))
    assert only_morning.id != afternoon.id

    (returned,) = await _poll(provider, AFTERNOON, now=_local(12, 30))
    assert returned.id == afternoon.id


async def test_touching_run_carries_a_finished_runs_id_on():
    # A message that starts where a finished run ended is that run continuing,
    # exactly as if both had been listed together: one warning, one id.
    provider = meteoalarm.MeteoAlarmProvider()
    (afternoon,) = await _poll(provider, AFTERNOON, now=_local(14))
    (carried,) = await _poll(provider, AFTERNOON, LATE_AFTERNOON, now=_local(15))
    assert carried.id == afternoon.id
    assert carried.onset == "2026-08-06T15:00:00+03:00"


async def test_fresh_instance_mints_as_before():
    # With nothing carried over, a new instance mints as on a first poll: the
    # one run listed takes the window-free id. That is every first install,
    # and a restart whose restore file was lost.
    before = meteoalarm.MeteoAlarmProvider()
    morning, afternoon = await _poll(before, MORNING, AFTERNOON, now=_local(10))

    after = meteoalarm.MeteoAlarmProvider()
    (reminted,) = await _poll(after, AFTERNOON, now=_local(12, 30))
    assert reminted.id == morning.id != afternoon.id


async def test_restored_instance_keeps_the_second_runs_id():
    # A restart between the two runs (#496). The claims travel in the restore
    # file as JSON, and the new instance gives the afternoon run the id the
    # store restored for it instead of the finished morning run's.
    before = meteoalarm.MeteoAlarmProvider()
    morning, afternoon = await _poll(before, MORNING, AFTERNOON, now=_local(10))
    saved = json.loads(json.dumps(before.export_state()))

    after = meteoalarm.MeteoAlarmProvider()
    after.restore_state(saved)
    (kept,) = await _poll(after, AFTERNOON, now=_local(12, 30))
    assert kept.id == afternoon.id != morning.id

    # The morning run closed while nothing was running. Its claim is held for
    # this first poll, so a run first listed now cannot take its id either.
    again = meteoalarm.MeteoAlarmProvider()
    again.restore_state(saved)
    kept, evening = await _poll(again, AFTERNOON, EVENING, now=_local(12, 30))
    assert kept.id == afternoon.id
    assert evening.id not in (morning.id, afternoon.id)


async def test_a_quiet_provider_exports_nothing():
    provider = meteoalarm.MeteoAlarmProvider()
    assert provider.export_state() == {}
    assert await _poll(provider, now=_local(10)) == []
    assert provider.export_state() == {}
    provider.restore_state({})  # a file from a provider that kept nothing


async def test_unreadable_saved_claims_are_dropped_with_a_warning(caplog):
    # A restore file this build cannot read must not fail the entry: the merge
    # mints as on a first poll and says why once.
    provider = meteoalarm.MeteoAlarmProvider()
    provider.restore_state({"episode_claims": {"begun_at": "yesterday"}})
    assert "discarding unreadable episode claims" in caplog.text

    (afternoon,) = await _poll(provider, AFTERNOON, now=_local(12, 30))
    fresh = meteoalarm.MeteoAlarmProvider()
    (expected,) = await _poll(fresh, AFTERNOON, now=_local(12, 30))
    assert afternoon.id == expected.id
