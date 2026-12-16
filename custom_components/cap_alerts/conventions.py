"""Per-source convention mechanism — declarative interpretive rules (issue #82).

A *convention* is an encoding that is true for one alert source and meaningless
everywhere else: which area-code prefixes denote water, which lifecycle token
means "this is over", how a source spells severity. They are not CAP 1.2; they
are local habits layered on top of it.

The governing split is **parse faithfully, interpret separately**. Providers and
``providers/cap.py`` reproduce what a feed actually published, losing nothing;
the convention rows hold the interpretation applied on top. That keeps the
shared CAP parser spec-pure — safe for every provider to reuse — and keeps
``normalize.py``, ``store.py`` and ``icons.py`` source-agnostic, since they
consult a row rather than hard-coding one source's vocabulary.

This module is the **mechanism** only: what a row may declare
(``SourceConventions``), the list-shaped stage contract, the shared identity
and timestamp helpers, and the registry rows resolve through. The rows
themselves, and every helper that reads one source's vocabulary, live beside
that source in ``providers/<name>_conventions.py`` and call ``register`` at
import. Importing the ``providers`` package registers every shipped source;
nothing here names one. That is what lets this half be hosted away from the
providers (issue #216): a new source is a module that registers a row, and
adding it touches nothing in the shared modules.

Rows are keyed by source, **not** by provider. A single provider can carry
several dialects — MeteoAlarm relays every EUMETNET member, and MeteoFrance
alone needs its own identity, green-marker, and episode handling — so
``conventions_for()`` resolves ``provider/sender`` before falling back to
``provider``. A sender-scoped row *replaces* the provider's rather than
layering on top of it, so it restates every rule it still wants.

Two hook shapes cover what a dialect can do. Most rules are per-alert
callables — ``severity``, ``identity``, ``keep``, ``icon`` — and stay pure
functions of one alert. The two that cannot be (splitting one message into
several, collapsing several into one) are list-shaped ``PipelineStage`` entries
bound to a named slot in the fetch. The provider owns the order and decides
where the slots sit; conventions declare stages, they never reorder the fetch:

    construct → [identity] → [explode] → [keep] → mode filters → [merge] → return

Every constraint in that order is load-bearing:

* **identity** first — it feeds entity ids, and everything downstream keys on
  them.
* **explode** before **keep** — markers are dropped per exploded region.
* **keep** before the provider's mode filters, so all three MeteoAlarm modes
  are equally protected.
* **merge** last, immediately before the fetch returns. It must precede the
  alert store, which keys incoming alerts by id and would silently drop one of
  any pair sharing the window-free id the merge produces.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from types import MappingProxyType
from typing import Any, Literal

from .model import CAPAlert

# ---------------------------------------------------------------------------
# List-shaped hooks
# ---------------------------------------------------------------------------


# ``(scheme, code, label)`` for one region an alert covers.
RegionEntry = tuple[str, str, str]


def _no_regions(alert: CAPAlert) -> tuple[RegionEntry, ...]:
    """Default ``regions_for``: the provider supplies no region entries."""
    return ()


def _aware(value: object) -> datetime:
    """An exported instant read back; ``ValueError`` unless it carries an offset."""
    parsed = datetime.fromisoformat(str(value))
    if parsed.tzinfo is None:
        raise ValueError(f"instant without an offset: {value!r}")
    return parsed


# ``(sender, phenomenon, region scope)``: an episode key less its window, the
# first three components ``episode_id`` hashes.
EpisodeKey = tuple[str, str, str]


@dataclass(slots=True)
class EpisodeClaim:
    """One id a merge stage handed out, and the window of the run holding it."""

    id: str
    onset: datetime
    reach: datetime


class EpisodeClaims:
    """Which id each run of an episode was first listed under.

    A merge stage sees one poll, and an id derived from what one poll lists
    moves when the run's first message finishes and leaves the list (#496). So
    the stage records the id it gave each run with the run's window, and the
    next poll's run that carries that window on keeps the id.

    Owned by whoever runs the stage across polls, a provider instance today,
    and held in memory only: a new instance starts with nothing remembered and
    the stage mints as it would on a first poll. The owner calls ``begin``
    once per poll, whether or not the poll lists anything for a stage to merge.
    An owner that outlives a restart carries the memory over with ``export``
    and ``load``.
    """

    def __init__(self) -> None:
        self._by_key: dict[EpisodeKey, list[EpisodeClaim]] = {}
        self._begun_at: datetime | None = None

    def begin(self, now: datetime) -> None:
        """Open one poll, forgetting the claims that are done.

        A claim goes once its window had already closed at the poll before
        this one, so it outlives its run by one poll. In that poll the alert
        store sees the finished run's id absent and ends it, and no new run
        can be given the id while the store still holds the old warning.
        """
        previous, self._begun_at = self._begun_at, now
        if previous is None:
            return
        for key in list(self._by_key):
            kept = [c for c in self._by_key[key] if c.reach > previous]
            if kept:
                self._by_key[key] = kept
            else:
                del self._by_key[key]

    def export(self) -> dict[str, Any]:
        """The memory as plain JSON values, empty when nothing is remembered."""
        if not self._by_key or self._begun_at is None:
            return {}
        return {
            "begun_at": self._begun_at.isoformat(),
            "claims": [
                {
                    "key": list(key),
                    "id": claim.id,
                    "onset": claim.onset.isoformat(),
                    "reach": claim.reach.isoformat(),
                }
                for key, claims in self._by_key.items()
                for claim in claims
            ],
        }

    def load(self, state: Mapping[str, Any]) -> None:
        """Replace the memory with an ``export``. All of it or none.

        The saved poll time comes back with the claims, so the first ``begin``
        ages them as if no restart had happened: one whose window had closed
        by the last poll before the save is forgotten there, and one that
        closed while nothing was running is held for the one poll in which
        the alert store ends the alert it restored for it.

        Raises ``KeyError``, ``TypeError`` or ``ValueError`` on a state this
        cannot read, and remembers nothing of it.
        """
        begun_at = _aware(state["begun_at"])
        by_key: dict[EpisodeKey, list[EpisodeClaim]] = {}
        for row in state["claims"]:
            sender, event_key, region_key = (str(part) for part in row["key"])
            by_key.setdefault((sender, event_key, region_key), []).append(
                EpisodeClaim(str(row["id"]), _aware(row["onset"]), _aware(row["reach"]))
            )
        self._by_key, self._begun_at = by_key, begun_at

    def held(self, key: EpisodeKey) -> list[EpisodeClaim]:
        """The claims remembered for one episode key, earliest window first."""
        return sorted(self._by_key.get(key, ()), key=lambda c: (c.onset, c.reach))

    def add(self, key: EpisodeKey, claim: EpisodeClaim) -> None:
        """Remember a newly minted id."""
        self._by_key.setdefault(key, []).append(claim)


@dataclass(frozen=True, slots=True)
class StageContext:
    """Everything a stage may read beyond the alerts themselves."""

    now: datetime
    # Empty outside the provider's region-picker mode.
    wanted_regions: frozenset[str] = frozenset()
    # The regions an alert covers, one ``(scheme, code, label)`` each, when the
    # provider can still supply them. A deliberate seam: ``CAPAlert`` flattens
    # every ``<area>`` into one comma-joined ``area_desc`` and one merged
    # geocode container, which destroys the name ↔ code pairing a region
    # explode depends on. The provider already resolves these entries for its
    # region picker, so routing them through here makes an exploded entity's
    # name the same string the user picked *by construction*, instead of
    # re-deriving the pairing rules a second time in this module.
    regions_for: Callable[[CAPAlert], tuple[RegionEntry, ...]] = _no_regions
    # The ids a merge stage handed out on earlier polls, when the caller keeps
    # them. None means every merge mints as on a first poll.
    claims: EpisodeClaims | None = None
    # How far each alert lies from the entry's position, in kilometres, by CAP
    # ``identifier``: 0.0 where it applies at the position, ``None`` where the
    # provider kept it without being able to measure it. ``None`` for the whole
    # mapping means the provider placed nothing, which is every mode where the
    # service did the matching and so everything returned applies. A merge
    # reads it to choose between messages that share an id (issue #463).
    distances_km: Mapping[str, float | None] | None = None


@dataclass(frozen=True, slots=True)
class PipelineStage:
    """A list-shaped dialect stage, bound to a named point in the fetch."""

    slot: Literal["explode", "merge"]
    run: Callable[[list[CAPAlert], StageContext], list[CAPAlert]]


# ---------------------------------------------------------------------------
# Shared timestamp helpers
# ---------------------------------------------------------------------------
#
# Every row that orders or compares CAP timestamps goes through these rather
# than comparing raw strings: window edges within one episode can carry
# different UTC offsets across a DST boundary, and a feed may drop the offset
# entirely.


def parse_timestamp(value: str) -> datetime | None:
    """Parse an ISO-8601 timestamp, or ``None`` when absent or unparseable."""
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def parse_instant(value: str) -> datetime | None:
    """Parse a timestamp to a comparable aware instant, or ``None``.

    Window edges within one episode can carry different UTC offsets across a
    DST boundary, and a feed may drop the offset entirely, so every comparison
    in this module goes through here rather than comparing raw values. Naive
    timestamps are read as UTC.
    """
    parsed = parse_timestamp(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed


def retirement_time(alert: CAPAlert, conventions: SourceConventions) -> datetime | None:
    """When a listed ``alert`` stops being live, or ``None`` when no time ends it.

    ``expires`` for most sources. A row that declares ``expires_grace`` moves
    it to ``expires`` plus the grace, capped at ``ends`` when the alert has
    one; an ``ends`` earlier than ``expires`` therefore wins outright. An
    alert with no parseable ``expires`` has no retirement time whatever its
    ``ends``, and one the row's ``grace_exempt`` hook names keeps its plain
    ``expires``. So does one whose ``expires`` is too late to add the grace
    to.

    This is the cutoff for an alert the source still lists
    (``normalize._compute_phase``). An alert that has left the feed is the
    store's business and ends at its plain ``expires``
    (``store._retain_on_absence``): the grace says the source is still
    vouching for a product, which an absent one no longer has.
    """
    expires_at = parse_instant(alert.expires)
    if expires_at is None or conventions.expires_grace is None:
        return expires_at
    if conventions.grace_exempt is not None and conventions.grace_exempt(alert):
        return expires_at
    try:
        cutoff = expires_at + conventions.expires_grace
    except OverflowError:
        # An ``expires`` so near the last date there is that the grace runs
        # past it (issue #483). Nothing follows such a time, so it stands as
        # its own cutoff, and an earlier ``ends`` still wins below.
        cutoff = expires_at
    ends_at = parse_instant(alert.ends or "")
    if ends_at is not None and ends_at < cutoff:
        return ends_at
    return cutoff


def ts_sort_key(value: str) -> tuple[int, float, str]:
    """Total ordering over ISO timestamps: instant when parseable, else text.

    Unparseable values sort last but stay deterministic.
    """
    parsed = parse_instant(value)
    if parsed is None:
        return (1, 0.0, value)
    return (0, parsed.timestamp(), value)


# --- identity -------------------------------------------------------------


def episode_id(
    sender: str,
    event_key: str,
    region_codes: Sequence[str],
    window_key: str,
    *,
    fallback: str,
) -> str:
    """Content-key identity for an episode dialect's alerts.

    Keys on sender + phenomenon + region set + window so a re-issue (fresh
    per-message identifier, same logical warning) keeps one stable id, while
    distinct phenomena and regions stay distinct entities. Shipped ids are
    minted by the merge stage with an *empty* ``window_key`` so they survive
    the message split; the window component survives only as the collision
    tie-breaker for a second live run of one episode key. A run then keeps
    the id it was minted under through ``EpisodeClaims``. Severity/color is
    intentionally excluded so an orange→red escalation updates the existing
    entity rather than spawning a new one. Falls back to hashing ``fallback``
    when every key component is empty (degenerate warning).
    """
    region_key = ";".join(sorted(region_codes))
    if not (sender or event_key or region_key or window_key):
        return hashlib.sha256(fallback.encode()).hexdigest()[:12]
    key = f"{sender}|{event_key}|{region_key}|{window_key}"
    return hashlib.sha256(key.encode()).hexdigest()[:12]


# ---------------------------------------------------------------------------
# The table
# ---------------------------------------------------------------------------


# Shared empty mapping for sources that declare no lifecycle vocabulary. A
# frozen/slots dataclass rejects a mutable default, so the field uses a
# ``default_factory`` returning this singleton (as ``model.CAPAlert`` does for
# ``geocodes``).
_NO_REMOVAL_REASONS: Mapping[str, str] = MappingProxyType({})

# Values for ``SourceConventions.absence_policy``. See the field for why
# retaining is the default.
ABSENCE_RETAIN = "retain"
ABSENCE_ENDS = "ends"


@dataclass(frozen=True, slots=True)
class SourceConventions:
    """Interpretive rules for one alert source. Every field is optional.

    An omitted field means "this source publishes no such signal", which is a
    declaration rather than an absence: ``classifies_marine`` is what the
    options flow asks before offering the exclude-marine toggle, instead of
    re-listing the supporting providers by hand.
    """

    # Area-code prefixes denoting marine/water zones. Empty when the source
    # publishes no marine discriminator.
    marine_code_prefixes: frozenset[str] = frozenset()
    # Provider-native ``lifecycle_status`` tokens meaning end-of-life, mapped to
    # the neutral reason published as ``removal_reason`` on ``incident_removed``
    # (``const.REMOVAL_REASON_*``). The keys are the terminal set normalization
    # tests against, so a token cannot end an alert without saying why.
    lifecycle_removal_reasons: Mapping[str, str] = field(
        default_factory=lambda: _NO_REMOVAL_REASONS
    )
    # Successor CAP identifier for an ending this source's own vocabulary maps
    # to ``REMOVAL_REASON_SUPERSEDED``, or None for a source that supplies no
    # such extraction. Consulted only after ``removal_reason`` has already
    # resolved to "superseded" (issue #190); the hook's own ``None`` return
    # means "the parameter is absent or unparseable this time", not "this
    # source never has one" — a source can be wired here and still omit the
    # key on many individual endings.
    superseded_by: Callable[[CAPAlert], str | None] | None = None
    # Source-specific severity derivation, or None to use CAP ``severity``.
    severity: Callable[[CAPAlert], str | None] | None = None
    # Replacement entity id for a finished alert, or None to keep the
    # provider's default. Runs after construction, so it reads the alert.
    identity: Callable[[CAPAlert], str | None] | None = None
    # False for a record this source publishes that is not a warning at all.
    keep: Callable[[CAPAlert], bool] | None = None
    # List-shaped stages, each bound to a named slot in the provider's fetch.
    stages: tuple[PipelineStage, ...] = ()
    # Icon classifier for this source, given the alert and its lowercased
    # classification event (``icons.classification_event``), which may be
    # empty. Returns an ``mdi:`` icon, or None to fall through to the shared
    # hazard vocabulary in ``icons.py``. Consulted *before* the empty-event
    # check there, so a source that classifies on a coded parameter can
    # answer without any event text; a source whose classifier reads text
    # returns None for an empty event itself.
    icon: Callable[[CAPAlert, str], str | None] | None = None
    # What ``language: auto`` means for this source: Home Assistant's UI
    # language in, the tag the provider selects ``<info>`` blocks on out.
    # Read on the provider row only — resolution runs before any sender is
    # known — and None for a source that takes no language, which leaves
    # ``auto`` in the options untouched.
    resolve_language: Callable[[str], str] | None = None
    # Maps a country-source entity's value — a code or a name, however a
    # geocoder spells it — to the country code this source is queried by, or
    # None for an unrecognised value. Provider row only, as above; None for a
    # source with no country scope, which is every shipped one but MeteoAlarm.
    country_code: Callable[[Any], str | None] | None = None
    # What an alert's absence from a reconciliation means for this source.
    # ``ABSENCE_RETAIN`` (the default) says absence is an observation failure
    # until proven otherwise: the store keeps the alert, marks it stale, and
    # waits for its ``expires`` or an explicit terminal signal. ``ABSENCE_ENDS``
    # says the feed publishes only live records and withdrawing one is how this
    # source announces the end, so absence terminates immediately — with or
    # without an ``expires`` on the record. A missing ``expires`` on one message
    # is not a statement about what withdrawal means for the source, so under
    # ``ABSENCE_RETAIN`` such an alert is retained (visibly stale) as long as
    # the source has another way to end it: a terminal vocabulary
    # (``lifecycle_removal_reasons``) or ``discovers_terminations``. With
    # neither, nothing could ever end it, and absence ends it after all
    # (``store._retain_on_absence``).
    #
    # Retaining is the safe default because a feed gap is indistinguishable
    # from a cancellation at the moment of observation, and the two errors are
    # not symmetric: retaining a finished alert shows a stale warning until its
    # published expiry, while dropping a live one silently clears a hazard from
    # the user's dashboard and then re-creates it as a *new* incident when the
    # feed recovers, fragmenting its history (RFC §1.2, §1.4 item 8). Declare
    # ``ABSENCE_ENDS`` only on positive evidence of the source's contract —
    # a feed documented (or observed) to withdraw records as its end-of-life
    # announcement. MeteoAlarm is the one shipped source that meets that bar
    # (#468): its country feeds withdraw a cancelled warning without ever
    # listing the Cancel, measured against the WIS2 stream on all 38 feeds
    # (the evidence is at the row). NWS and ECCC publish terminal signals of
    # their own, and WMO's RSS sources are exactly the lossy feeds retention
    # exists to protect, so declaring it there on speculation would forfeit
    # the protection.
    absence_policy: str = ABSENCE_RETAIN
    # False for a source that never publishes CAP ``<geocode>`` at all, which
    # is what the options flow asks before offering the area-code narrowing
    # field — on such a source the coordinator's geocode filter can only ever
    # trip its fail-loud path and leave the entry permanently unavailable.
    # Unlike the other fields the default here is positive, because geocodes
    # are the CAP norm rather than a per-source signal: every shipped source
    # except GDACS publishes them, so the flag marks the exception.
    publishes_geocodes: bool = True
    # True when the provider actively fetches terminations the active feed
    # omits, rather than waiting for one to arrive. NWS is the case: it
    # publishes cancellations as VTEC ``CAN`` products but never on
    # ``/alerts/active``, so the provider queries them separately.
    #
    # Read by ``store._retain_on_absence`` as one of the three ways an alert
    # can eventually be ended. It matters only for alerts with no ``expires``,
    # where time cannot end them: retaining one is safe if a termination will
    # be fetched, and unsafe if nothing will ever arrive. A source with no
    # expiry, no terminal vocabulary and no lookup has no exit at all, and
    # retaining its alerts would leave entities that outlive the hazard
    # indefinitely — measured on WMO, where two authorities publish no
    # ``<expires>`` on any alert.
    discovers_terminations: bool = False
    # How long the source keeps listing an alert past its ``expires`` while
    # the follow-up product is on its way, or ``None`` when ``expires`` is the
    # end. With a grace set, an alert the feed still lists retires at
    # ``expires`` plus the grace, and never later than its ``ends``
    # (``retirement_time``); one that has left the feed still ends at
    # ``expires``. NWS is the case (issue #470): an office's routine update
    # can land after its predecessor's ``expires``, and the active feed keeps
    # listing the old product until it does; retiring at ``expires`` removed
    # the alert and created it again a poll later. ``ends`` bounds it because
    # NWS drops an alert at ``ends`` even when ``expires`` is later, and keeps
    # Alaska's unreplaceable marine products until ``ends`` however stale.
    expires_grace: timedelta | None = None
    # Alerts the grace must not cover: a message that itself says the event
    # is over for its area. No follow-up is due for one, so listing it past
    # ``expires`` vouches for nothing. NWS lists a watch its office upgraded
    # for about a day after the 16-minute ``expires`` of the upgrade message.
    # Read only where ``expires_grace`` is set.
    grace_exempt: Callable[[CAPAlert], bool] | None = None

    @property
    def classifies_marine(self) -> bool:
        """True when this source can tell marine zones from land zones."""
        return bool(self.marine_code_prefixes)

    def stages_at(
        self, slot: str
    ) -> tuple[Callable[[list[CAPAlert], StageContext], list[CAPAlert]], ...]:
        """The stage callables registered at ``slot``, in declaration order."""
        return tuple(stage.run for stage in self.stages if stage.slot == slot)


# Every field empty: a source with no registered conventions gets pure CAP
# handling rather than an error, so an unknown provider degrades gracefully.
_NO_CONVENTIONS = SourceConventions()

# The rows in force, keyed ``provider`` or ``provider/sender``. A provider
# declares its rows (``AlertProvider.conventions``) and the coordinator hands
# them here when it builds the provider, so the neutral modules can resolve a
# row from the strings an alert carries. Read-only to everyone else.
_REGISTRY: dict[str, SourceConventions] = {}
CONVENTIONS: Mapping[str, SourceConventions] = MappingProxyType(_REGISTRY)


def register_source(rows: Mapping[str, SourceConventions]) -> None:
    """Put one provider's declared rows into force.

    Idempotent for the same objects, which is what a second config entry on
    the same provider sends. Two providers claiming one key is a wiring bug
    and raises.
    """
    for key, conventions in rows.items():
        existing = _REGISTRY.get(key)
        if existing is not None and existing is not conventions:
            raise ValueError(f"conventions for {key!r} are already registered")
        _REGISTRY[key] = conventions


def row_for(
    rows: Mapping[str, SourceConventions], provider: str, sender: str = ""
) -> SourceConventions:
    """Resolve a source's row from ``rows``, most specific key first.

    Tries ``"{provider}/{sender}"`` before ``provider`` so a single provider
    can host per-sender dialects, and falls back to an all-empty row for
    sources ``rows`` does not know.
    """
    if sender:
        scoped = rows.get(f"{provider}/{sender}")
        if scoped is not None:
            return scoped
    return rows.get(provider, _NO_CONVENTIONS)


def conventions_for(provider: str, sender: str = "") -> SourceConventions:
    """Resolve a source's row from the rows in force (see ``row_for``)."""
    return row_for(CONVENTIONS, provider, sender)


def is_marine_code(codes: Iterable[str], conventions: SourceConventions) -> bool:
    """True when any area code carries one of the source's marine prefixes.

    Sources whose prefixes are fixed-width (NWS's two-char UGC block) and those
    testing a leading run (ECCC's ``"00…"``) are the same test, so both go
    through this one predicate.
    """
    prefixes = conventions.marine_code_prefixes
    if not prefixes:
        return False
    return any(code.startswith(prefix) for code in codes for prefix in prefixes)
