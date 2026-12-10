"""Convention table resolution and predicates (issue #82)."""

import json
from datetime import datetime, timezone

import pytest

from custom_components.cap_alerts.conventions import (
    CONVENTIONS,
    EpisodeClaim,
    EpisodeClaims,
    SourceConventions,
    StageContext,
    conventions_for,
    is_marine_code,
)
from custom_components.cap_alerts.providers.eccc_conventions import eccc_superseded_by
from custom_components.cap_alerts.providers.meteoalarm_conventions import (
    FMI_EPISODES,
    FMI_SENDER,
    METEOFRANCE_EPISODES,
    METEOFRANCE_SENDER,
    meteoalarm_awareness_severity,
)
from custom_components.cap_alerts.providers.nws_conventions import nws_vtec_severity

# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


def test_unknown_provider_gets_empty_conventions():
    # An unregistered source degrades to pure CAP handling rather than raising.
    conv = conventions_for("does-not-exist")
    assert conv.marine_code_prefixes == frozenset()
    assert dict(conv.lifecycle_removal_reasons) == {}
    assert conv.severity is None
    assert conv.classifies_marine is False


def test_sender_falls_back_to_provider_entry():
    # No sender-scoped entry exists yet, so a sender must not lose the
    # provider's conventions.
    assert conventions_for("nws", "w-nws.webmaster@noaa.gov") is CONVENTIONS["nws"]


def test_register_source_rejects_a_second_claim_on_a_key():
    # Two providers declaring one key is a wiring bug; the same objects again
    # (a second entry on one provider) is the normal case and a no-op.
    from custom_components.cap_alerts.conventions import register_source

    register_source({"nws": CONVENTIONS["nws"]})
    with pytest.raises(ValueError, match="already registered"):
        register_source({"nws": SourceConventions()})


def test_sender_scoped_entry_wins_when_present(monkeypatch):
    # The MeteoFrance case the table is shaped for: one provider, several
    # dialects. Patched over the shipped entry so the lookup is tested on its
    # own, independently of what that dialect happens to declare.
    scoped = SourceConventions(lifecycle_removal_reasons={"over": "ended"})
    patched = dict(CONVENTIONS)
    patched["meteoalarm/vigilance@meteo.fr"] = scoped
    monkeypatch.setattr("custom_components.cap_alerts.conventions.CONVENTIONS", patched)
    assert conventions_for("meteoalarm", "vigilance@meteo.fr") is scoped
    assert conventions_for("meteoalarm", "other@example.org").severity is not None


# ---------------------------------------------------------------------------
# Sender dialects (issue #88)
# ---------------------------------------------------------------------------


def test_meteofrance_entry_carries_every_hook():
    # The shipped sender dialect: identity, green-marker drop, and both
    # list-shaped stages resolve ahead of the provider entry.
    conventions = conventions_for("meteoalarm", METEOFRANCE_SENDER)
    assert conventions is CONVENTIONS[f"meteoalarm/{METEOFRANCE_SENDER}"]
    assert conventions is not CONVENTIONS["meteoalarm"]
    # Restated, not inherited — a sender entry replaces the provider's rather
    # than layering on top, so a French alert must not lose awareness_level
    # severity on the way through.
    assert conventions.severity is meteoalarm_awareness_severity
    assert conventions.identity is not None
    assert conventions.keep is not None
    assert [stage.slot for stage in conventions.stages] == ["explode", "merge"]


def test_fmi_entry_declares_the_episode_stages_and_nothing_else():
    # The second episode dialect (issue #98). It declares the same two stages
    # and restates the MeteoAlarm severity derivation, but neither per-alert
    # hook: Finland publishes no green/no-warning markers to drop, and the
    # merge re-mints every shipped id, so there is nothing for `identity` to do.
    conventions = conventions_for("meteoalarm", FMI_SENDER)
    assert conventions is CONVENTIONS[f"meteoalarm/{FMI_SENDER}"]
    assert conventions.severity is meteoalarm_awareness_severity
    assert [stage.slot for stage in conventions.stages] == ["explode", "merge"]
    assert conventions.keep is None
    assert conventions.identity is None


def test_episode_dialects_share_everything_but_the_run_rule():
    # The point of declaring the dialect: two senders, one pipeline. If these
    # ever became the same predicate the second dialect would stop being data.
    # The tie-breaker window key is part of the run rule — it must be exactly
    # as fine as the split can cut, and the two rules cut at different grains.
    assert METEOFRANCE_EPISODES.sender != FMI_EPISODES.sender
    assert METEOFRANCE_EPISODES.split is not FMI_EPISODES.split
    assert METEOFRANCE_EPISODES.window_key is not FMI_EPISODES.window_key


def test_other_meteoalarm_senders_keep_the_provider_entry():
    conventions = conventions_for("meteoalarm", "dwd@dwd.de")
    assert conventions is CONVENTIONS["meteoalarm"]
    assert conventions.identity is None
    assert conventions.keep is None
    assert conventions.stages == ()


def test_stages_at_selects_by_slot():
    conventions = conventions_for("meteoalarm", METEOFRANCE_SENDER)
    (explode,) = conventions.stages_at("explode")
    (merge,) = conventions.stages_at("merge")
    assert explode is not merge
    assert conventions.stages_at("no-such-slot") == ()


def test_source_without_conventions_has_every_slot_empty():
    # What makes the provider pipeline safe to run unconditionally: an
    # unregistered source declares nothing at any hook, rather than raising.
    conventions = conventions_for("does-not-exist")
    assert conventions.identity is None
    assert conventions.keep is None
    assert conventions.stages == ()
    assert conventions.stages_at("explode") == conventions.stages_at("merge") == ()


@pytest.mark.parametrize("sender", [METEOFRANCE_SENDER, FMI_SENDER])
def test_stages_pass_foreign_senders_through_untouched(alert_factory, sender):
    # Stages are handed the whole batch, so each one has to leave alerts from
    # senders it does not own exactly as they were.
    conventions = conventions_for("meteoalarm", sender)
    alerts = [alert_factory(provider="meteoalarm", sender="dwd@dwd.de")]
    ctx = StageContext(
        now=datetime(2026, 8, 5, tzinfo=timezone.utc),
        wanted_regions=frozenset({"DE123"}),
    )
    for run in conventions.stages_at("explode") + conventions.stages_at("merge"):
        assert run(list(alerts), ctx) == alerts


def test_episode_claim_outlives_its_window_by_one_poll():
    # The alert store needs one poll to see a finished run's id absent and end
    # it, so the claim is still held in the first poll after its window.
    key = ("sender", "1", "FI809")
    hour = [datetime(2026, 8, 6, h, tzinfo=timezone.utc) for h in range(6)]
    claims = EpisodeClaims()
    claims.begin(hour[0])
    claims.add(key, EpisodeClaim("later", hour[3], hour[5]))
    claims.add(key, EpisodeClaim("earlier", hour[0], hour[2]))

    claims.begin(hour[1])
    assert [c.id for c in claims.held(key)] == ["earlier", "later"]
    claims.begin(hour[3])  # the first poll after "earlier" closed
    assert [c.id for c in claims.held(key)] == ["earlier", "later"]
    claims.begin(hour[4])
    assert [c.id for c in claims.held(key)] == ["later"]
    claims.begin(hour[5])
    claims.begin(hour[5])
    assert claims.held(key) == []


def _claims_with_two(hour: list[datetime]) -> EpisodeClaims:
    claims = EpisodeClaims()
    claims.begin(hour[1])
    claims.add(("sender", "1", "FI809"), EpisodeClaim("earlier", hour[0], hour[2]))
    claims.add(("sender", "1", "FI809"), EpisodeClaim("later", hour[3], hour[5]))
    claims.add(("sender", "2", ""), EpisodeClaim("other", hour[0], hour[5]))
    return claims


def test_episode_claims_round_trip():
    # What a restart carries over: the same claims under the same keys, in
    # plain JSON values, and nothing at all when nothing is remembered.
    hour = [datetime(2026, 8, 6, h, tzinfo=timezone.utc) for h in range(6)]
    assert EpisodeClaims().export() == {}

    exported = _claims_with_two(hour).export()
    restored = EpisodeClaims()
    restored.load(json.loads(json.dumps(exported)))

    assert restored.export() == exported
    assert restored.held(("sender", "1", "FI809")) == [
        EpisodeClaim("earlier", hour[0], hour[2]),
        EpisodeClaim("later", hour[3], hour[5]),
    ]
    assert [c.id for c in restored.held(("sender", "2", ""))] == ["other"]


def test_restored_claims_age_from_the_saved_poll():
    # The poll time is saved with the claims, so a restart does not reset the
    # clock: a claim that closed during the downtime is held for the first
    # poll, the one in which the store ends the alert it restored, and gone
    # at the second.
    hour = [datetime(2026, 8, 6, h, tzinfo=timezone.utc) for h in range(6)]
    key = ("sender", "1", "FI809")
    restored = EpisodeClaims()
    restored.load(_claims_with_two(hour).export())  # saved at hour 1

    restored.begin(hour[4])
    assert [c.id for c in restored.held(key)] == ["earlier", "later"]
    restored.begin(hour[4])
    assert [c.id for c in restored.held(key)] == ["later"]


@pytest.mark.parametrize(
    "state",
    [
        {},
        {"begun_at": "2026-08-06T01:00:00+00:00"},
        {"begun_at": "not a time", "claims": []},
        {"begun_at": "2026-08-06T01:00:00", "claims": []},
        {"begun_at": "2026-08-06T01:00:00+00:00", "claims": [{"key": ["a", "b"]}]},
        {"begun_at": "2026-08-06T01:00:00+00:00", "claims": 7},
    ],
)
def test_unreadable_claims_load_nothing(state):
    hour = [datetime(2026, 8, 6, h, tzinfo=timezone.utc) for h in range(6)]
    claims = _claims_with_two(hour)
    before = claims.export()
    with pytest.raises((KeyError, TypeError, ValueError)):
        claims.load(state)
    # All or none: what was remembered is still there.
    assert claims.export() == before


# ---------------------------------------------------------------------------
# Marine classification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["nws", "eccc"])
def test_marine_classifying_providers(provider):
    assert conventions_for(provider).classifies_marine is True


@pytest.mark.parametrize("provider", ["meteoalarm", "wmo"])
def test_non_marine_classifying_providers(provider):
    # Declared absence, not an oversight: these feeds publish no marine
    # discriminator, which is why the options flow withholds the toggle.
    assert conventions_for(provider).classifies_marine is False


def test_is_marine_code_empty_prefixes_is_always_false():
    conv = conventions_for("wmo")
    assert is_marine_code(("ANZ450", "004310"), conv) is False


# ---------------------------------------------------------------------------
# Geocode publication
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("provider", ["nws", "eccc", "meteoalarm", "wmo"])
def test_geocode_publishing_providers(provider):
    assert conventions_for(provider).publishes_geocodes is True


def test_bbk_never_publishes_geocodes():
    # ``area[]`` on warnung.bund.de carries areaDesc only (issue #66).
    assert conventions_for("bbk").publishes_geocodes is False


def test_au_withholds_geocode_narrowing():
    # Each state feed publishes one constant ISO 3166-2 code (``AU-NSW``), so
    # a prefix could only match everything or nothing (issue #127).
    assert conventions_for("au").publishes_geocodes is False


def test_gdacs_never_publishes_geocodes():
    # Declared absence: no GDACS CAP body carries a <geocode>, so the
    # area-code narrowing option is withheld from its options flow.
    assert conventions_for("gdacs").publishes_geocodes is False


def test_unknown_provider_defaults_to_publishing_geocodes():
    # The default is positive — geocodes are the CAP norm — so a future
    # provider keeps the option unless its conventions opt out.
    assert conventions_for("does-not-exist").publishes_geocodes is True


def test_is_marine_code_matches_nws_two_char_block():
    conv = conventions_for("nws")
    assert is_marine_code(("ANZ450",), conv) is True
    assert is_marine_code(("OHC049", "GMZ650"), conv) is True
    assert is_marine_code(("OHC049", "NYZ072"), conv) is False
    assert is_marine_code((), conv) is False


def test_is_marine_code_matches_eccc_water_block():
    conv = conventions_for("eccc")
    assert is_marine_code(("004310",), conv) is True
    assert is_marine_code(("071100", "004410"), conv) is True
    assert is_marine_code(("071100",), conv) is False


def test_is_marine_code_ignores_codes_shorter_than_a_prefix():
    # Guards the prefix predicate against a truncated code being read as a
    # partial match.
    assert is_marine_code(("A",), conventions_for("nws")) is False


# ---------------------------------------------------------------------------
# Lifecycle removal reasons (issue #108)
# ---------------------------------------------------------------------------


def test_eccc_declares_a_reason_for_every_terminal_token():
    # The keys double as the terminal set _compute_phase tests against, so a
    # token that retires an alert always has a reason to publish with it.
    assert dict(conventions_for("eccc").lifecycle_removal_reasons) == {
        "ended": "ended",
        "cancelled": "ended",
        "transitioned_out": "superseded",
    }


@pytest.mark.parametrize("provider", ["nws", "meteoalarm", "wmo"])
def test_only_eccc_declares_lifecycle_vocabulary(provider):
    # No other shipped source publishes a termination token, which is what
    # keeps their removal payloads free of the key.
    assert dict(conventions_for(provider).lifecycle_removal_reasons) == {}


# ---------------------------------------------------------------------------
# Successor extraction — Transitioned_Out_CAP_Reference (issue #190)
# ---------------------------------------------------------------------------


def test_only_eccc_declares_a_superseded_by_hook():
    assert conventions_for("eccc").superseded_by is eccc_superseded_by
    for provider in ("nws", "meteoalarm", "wmo"):
        assert conventions_for(provider).superseded_by is None


def test_eccc_superseded_by_parses_the_reference(alert_factory):
    alert = alert_factory(
        provider="eccc",
        parameters={
            "layer:EC-MSC-SMC:1.1:Transitioned_Out_CAP_Reference": (
                "cap-pac@canada.ca,2.49.0.1.124.20260902154500.5678,"
                "2026-09-02T15:45:00-04:00;013300"
            )
        },
    )
    assert eccc_superseded_by(alert) == "2.49.0.1.124.20260902154500.5678"


def test_eccc_superseded_by_tolerates_a_comma_bearing_identifier(alert_factory):
    # Mirrors providers/cap.py::_parse_references — the identifier is
    # everything between the first and last comma-separated field.
    alert = alert_factory(
        provider="eccc",
        parameters={
            "layer:EC-MSC-SMC:1.1:Transitioned_Out_CAP_Reference": (
                "cap-pac@canada.ca,id,with,commas,2026-09-02T15:45:00-04:00;013300"
            )
        },
    )
    assert eccc_superseded_by(alert) == "id,with,commas"


@pytest.mark.parametrize(
    "parameters",
    [
        None,
        {},
        {"layer:EC-MSC-SMC:1.1:Transitioned_Out_CAP_Reference": ""},
        {"layer:EC-MSC-SMC:1.1:Transitioned_Out_CAP_Reference": "   "},
        # Missing the sent field entirely — only two comma-separated parts.
        {
            "layer:EC-MSC-SMC:1.1:Transitioned_Out_CAP_Reference": (
                "cap-pac@canada.ca,2.49.0.1.124.x;013300"
            )
        },
        # Right shape, wrong parameter key (a 1.0 layer, never observed live).
        {
            "layer:EC-MSC-SMC:1.0:Transitioned_Out_CAP_Reference": (
                "cap-pac@canada.ca,2.49.0.1.124.x,2026-09-02T15:45:00-04:00;013300"
            )
        },
    ],
)
def test_eccc_superseded_by_none_when_absent_or_malformed(alert_factory, parameters):
    alert = alert_factory(provider="eccc", parameters=parameters)
    assert eccc_superseded_by(alert) is None


# ---------------------------------------------------------------------------
# Severity derivations — None means "no signal, use CAP severity"
# ---------------------------------------------------------------------------


def test_nws_vtec_severity_without_vtec_returns_none(alert_factory):
    assert nws_vtec_severity(alert_factory(provider="nws")) is None


def test_nws_vtec_severity_escalates_tornado_warning(alert_factory):
    alert = alert_factory(
        parameters={"VTEC": ["/O.NEW.KOKX.TO.W.0042.260414T1947Z-260414T2045Z/"]}
    )
    assert nws_vtec_severity(alert) == "extreme"


def test_nws_vtec_severity_maps_significance(alert_factory):
    watch = alert_factory(
        parameters={"VTEC": ["/O.NEW.KOKX.HT.A.0042.260414T1947Z-260414T2045Z/"]}
    )
    advisory = alert_factory(
        parameters={"VTEC": ["/O.NEW.KOKX.HT.Y.0042.260414T1947Z-260414T2045Z/"]}
    )
    assert nws_vtec_severity(watch) == "moderate"
    assert nws_vtec_severity(advisory) == "minor"


def test_nws_vtec_severity_reads_the_parameter_in_either_shape(alert_factory):
    # The provider copies NWS's list-valued ``parameters`` through verbatim
    # (#292); a bare string is accepted too, as ``_nws_parameter`` promises.
    assert (
        nws_vtec_severity(
            alert_factory(
                parameters={"VTEC": "/O.NEW.KOKX.HT.A.0042.260414T1947Z-260414T2045Z/"}
            )
        )
        == "moderate"
    )
    assert nws_vtec_severity(alert_factory(parameters={"VTEC": []})) is None


def test_nws_vtec_severity_declines_an_unparseable_string(alert_factory):
    # A VTEC the pattern cannot read is no signal, not a wrong one: the CAP
    # severity string decides, exactly as with no VTEC at all.
    assert nws_vtec_severity(alert_factory(parameters={"VTEC": ["/nope/"]})) is None


def test_meteoalarm_awareness_severity_reads_colour_token(alert_factory):
    alert = alert_factory(parameters={"awareness_level": "3; orange; Severe"})
    assert meteoalarm_awareness_severity(alert) == "severe"


def test_meteoalarm_awareness_severity_none_when_absent_or_malformed(alert_factory):
    assert meteoalarm_awareness_severity(alert_factory(parameters=None)) is None
    assert meteoalarm_awareness_severity(alert_factory(parameters={})) is None
    assert (
        meteoalarm_awareness_severity(
            alert_factory(parameters={"awareness_level": "3"})
        )
        is None
    )
    assert (
        meteoalarm_awareness_severity(
            alert_factory(parameters={"awareness_level": "3; mauve; ?"})
        )
        is None
    )


def test_every_retaining_source_has_a_way_out():
    """No shipped source can retain an expiry-less alert it can never end.

    ``store._retain_on_absence`` keeps an alert with no ``expires`` only when
    the source declares a terminal vocabulary or fetches terminations itself.
    A source with neither, left on the default retain policy, would strand an
    expiry-less alert as an entity that never goes away — the WMO case, where
    two of 113 authorities publish no ``<expires>`` on any alert.

    WMO is expected in the exception list: it has no exit, so absence stays
    authoritative for its expiry-less alerts, which is the safe direction.
    This guards the *combination*, so adding a source without thinking about
    it fails here rather than in someone's entity registry.
    """
    from custom_components.cap_alerts.conventions import ABSENCE_RETAIN

    without_exit = {
        key
        for key, conv in CONVENTIONS.items()
        if conv.absence_policy == ABSENCE_RETAIN
        and not conv.lifecycle_removal_reasons
        and not conv.discovers_terminations
    }
    # These fall back to absence-terminates for expiry-less alerts, by design.
    # For GDACS that fallback *is* the lifecycle: no CAP body carries an
    # <expires>, so withdrawal from the 24-hour index is what ends an event.
    # BBK's MoWaS documents carry no <expires> either, and warnung.bund.de
    # lists live warnings only, so withdrawal is the end there too. GeoSphere
    # puts an end time on every warning, so time ends it before absence has to.
    # FMI stays on the retain policy for its merged ids (see the next test).
    assert without_exit == {
        "wmo",
        "gdacs",
        "bbk",
        "au",
        "geosphere",
        f"meteoalarm/{FMI_SENDER}",
    }


def test_meteoalarm_absence_ends_except_for_fmi():
    """Withdrawal ends a MeteoAlarm warning, on every row but Finland's (#468).

    The country feeds never list a Cancel, so the provider row declares
    ``ABSENCE_ENDS``. A sender row replaces the provider's, so MeteoFrance has
    to restate it. FMI must not: its merge hands a finished run's id to the
    next run, and the next run's own id would then end as a cancel before the
    warning starts.
    """
    from custom_components.cap_alerts.conventions import ABSENCE_ENDS, ABSENCE_RETAIN

    assert conventions_for("meteoalarm").absence_policy == ABSENCE_ENDS
    assert conventions_for("meteoalarm", "dwd@dwd.de").absence_policy == ABSENCE_ENDS
    assert (
        conventions_for("meteoalarm", METEOFRANCE_SENDER).absence_policy == ABSENCE_ENDS
    )
    assert conventions_for("meteoalarm", FMI_SENDER).absence_policy == ABSENCE_RETAIN
