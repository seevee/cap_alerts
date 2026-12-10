"""Alert store — inter-poll diffing, transition detection, event firing."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

from .const import (
    EVENT_INCIDENT_CREATED,
    EVENT_INCIDENT_REMOVED,
    EVENT_INCIDENT_UPDATED,
    REMOVAL_REASON_SUPERSEDED,
)
from .conventions import ABSENCE_RETAIN, conventions_for
from .model import CAPAlert

_LOGGER = logging.getLogger(__name__)

# Fields whose changes automations typically care about. Anything outside
# this allowlist (normalized timestamps, parameters dict, geometry, etc.)
# would be noise in ``changed_fields``.
CHANGED_FIELDS_ALLOWLIST: tuple[str, ...] = (
    "headline",
    "description",
    "instruction",
    "severity_normalized",
    "phase",
    "expires",
    "ends",
    "area_desc",
)

# How long the store remembers an ending it has already announced (issue #145).
#
# Idle time, not absolute age: a terminal record that a tombstone suppresses
# refreshes it, so the clock only runs while that record is absent from what we
# fetch. What the tombstone has to outlive is therefore an absence-and-return,
# not a poll interval — and those are long. The NAAD host-gap probe has sampled
# ``rss.alertready.ca`` every 15 minutes since 2026-07-30; across 1340 samples
# individual records went missing and came back after as much as ~21 h, ended
# alerts among them, with the persistence to rule out propagation lag. 48 h
# clears the measured worst case with headroom.
#
# Erring long is close to free. Any non-terminal sighting clears the tombstone,
# and ids are OID- or hash-derived, so one is never recycled onto a different
# incident — an over-long tombstone suppresses nothing a consumer wanted. Erring
# short re-fires a removal for an alert that already ended, which is the bug.
TOMBSTONE_IDLE_TTL = timedelta(hours=48)

# The fields a restart restore keeps per live alert (issue #350), and the only
# ones. ``event``, ``severity_normalized``, ``area_desc`` and ``phase`` are
# what a removal payload carries and what a first sighting may diff on;
# ``expires`` and ``sender`` are what the absence rule reads, the policy
# resolving per sender; ``identifier`` lets a successor revision supersede the
# record through ``references`` instead of standing beside it. No content:
# headline, description and geometry are refilled by the first fetch, and
# persisting them is what RFC §2.5 argues against. The alert id is the key.
RECORD_FIELDS: tuple[str, ...] = (
    "identifier",
    "sender",
    "event",
    "area_desc",
    "severity_normalized",
    "phase",
    "expires",
)

# What a first sighting of a restored record is allowed to report as changed:
# the allowlist, less the content the record never had. A headline we have
# not seen since before the restart is not news; a severity that moved is.
RESTORED_DIFF_FIELDS: tuple[str, ...] = tuple(
    name for name in CHANGED_FIELDS_ALLOWLIST if name in RECORD_FIELDS
)


def record_from_alert(alert: CAPAlert) -> dict[str, str]:
    """The persisted fields of a live alert, for the restore file."""
    return {name: str(getattr(alert, name)) for name in RECORD_FIELDS}


def alert_from_record(
    alert_id: str, provider: str, record: Mapping[str, Any]
) -> CAPAlert:
    """A ``CAPAlert`` carrying only what the record kept.

    Unknown keys are ignored and missing ones take the dataclass default, so
    a file written by another version of the record still loads.
    """
    kwargs: dict[str, Any] = {
        name: str(record[name]) for name in RECORD_FIELDS if name in record
    }
    return CAPAlert(id=alert_id, provider=provider, **kwargs)


class AlertStore:
    """Tracks alert state across poll cycles for transition detection."""

    def __init__(
        self,
        entry_id: str,
        provider: str,
        *,
        fire: Callable[[str, dict[str, Any]], None],
        lookup_entity_id: Callable[[str], str | None],
        known_at_boot: Mapping[str, str] | None = None,
        defer_until_registered: bool = False,
    ) -> None:
        """Build a store over the two things it needs from its host.

        ``fire`` publishes one event (type, payload); ``lookup_entity_id``
        answers which entity, if any, is registered for an alert id. Both are
        callables rather than a ``hass`` because the store is otherwise pure
        bookkeeping, and the host — this integration's coordinator today — is
        the one that knows how entities are named and where events go.
        """
        self._fire = fire
        self._lookup_entity_id = lookup_entity_id
        self._entry_id = entry_id
        self._provider = provider
        self._previous: dict[str, CAPAlert] = {}
        # Whether a created/updated event for an alert with no entity yet waits
        # for ``release`` (issue #249). ``process()`` runs inside the
        # coordinator's update, and the alert's entity is only added by the
        # sensor platform's listener afterwards, so the registry lookup in
        # ``_fire_event`` missed on every first sighting and ``incident_created``
        # never carried ``entity_id``. Off by default only because the store's
        # unit tests build it over a mock ``hass`` with no platform behind it
        # and read events off the bus in firing order; nothing parks forever
        # either way, ``process()`` flushes leftovers first thing. The
        # coordinator, the one production constructor, turns it on.
        self._defer_until_registered = defer_until_registered
        # alert id → (event type, payload) waiting for the entity to register.
        # At most one per id: a reconciliation fires one created/updated per
        # alert, and the next one flushes before it fires anything. Released by
        # ``release`` with the entity_id the platform assigned, or flushed by
        # the next ``process()``.
        self._deferred: dict[str, tuple[str, dict[str, Any]]] = {}
        # id → ISO timestamp of the last reconciliation that observed the alert.
        # Kept beside the alerts rather than on them so that confirming an alert
        # does not rewrite an attribute every cycle: ``last_confirmed`` is only
        # stamped onto a record once it has actually gone unconfirmed, which
        # keeps steady-state polling from writing a fresh recorder row per poll.
        self._last_seen: dict[str, str] = {}
        # id → when an already-announced ending was last observed. An alert that
        # reaches a terminal phase is dropped from the active set, so it leaves
        # ``_previous`` and the next reconciliation would read the same record as
        # a first sighting that is already terminal — and announce the ending
        # again, once per cycle, for as long as the source keeps publishing it
        # (issue #145). This is the memory that ``_previous`` cannot carry.
        self._tombstones: dict[str, datetime] = {}
        # CAP <identifier> → when an already-announced ending was last observed,
        # alongside ``_tombstones``. A revision that re-issues an ended record
        # gets a fresh bilingual key (``sent`` is a key input), so the new id
        # has no tombstone of its own even though it is the same ending
        # (issue #185). The identifier survives that key change: a terminal
        # alert whose ``references`` name an identifier already recorded here
        # is that same ending under a new key, not a new one. Revival (the
        # lineage going live again) pops the referenced identifiers back out,
        # so a later, genuine ending of the same lineage is not swallowed too.
        self._tombstoned_identifiers: dict[str, datetime] = {}
        # id → when the store ended it because the source stopped listing it
        # before its ``expires``. If the same id is then listed live again,
        # the source had dropped a live alert and the ending was a false
        # all-clear, which nothing else would show: the revival is an ordinary
        # first sighting. Kept only to log that case, at info so a source whose
        # feed blinks (the Australian states) does not fill the log at the
        # default level; aged out with the tombstones. Scope changes and supersession are not recorded here.
        self._ended_on_absence: dict[str, datetime] = {}
        # Alert ids this entry had entities for before the boot, not yet seen by
        # a reconciliation (issue #250), mapped to the event name the registry
        # recorded for each. The store is in-memory, so after a restart
        # ``_previous`` is empty and every live alert would read as new; the
        # entity registry survived, and the host hands over the ids under this
        # entry's prefix, which are exactly the set known before the boot
        # (``coordinator.known_alert_entities``). An id seen live is
        # re-validated silently; one still unseen by the second fetch-backed
        # reconciliation is announced as ended, and the sensor platform holds
        # its entity until then. The event name is the entity's
        # ``original_name``: ``AlertEntity.name`` is the alert's ``event``, and
        # that is all the registry keeps of the content, so it is all the
        # removal can carry.
        self._known_at_boot: dict[str, str] = dict(known_at_boot or {})
        # Alert ids seeded from the restore file (issue #350) whose record in
        # ``_previous`` still carries only the persisted fields. A sighting
        # replaces the record with the live one and drops the id; until then a
        # diff against it is limited to ``RESTORED_DIFF_FIELDS``. An absent
        # record retained to its expiry stays restored for as long as it is
        # retained.
        self._restored: set[str] = set()
        self._seeded_count = 0
        self._reconciliations = 0
        # Events this reconciliation fired or parked (issue #323): what the
        # last-updated sensor stamps. Reset once the previous cycle's parked
        # events have gone out, so a late release is not this cycle's news.
        self._transitions = 0
        # True until the first fetch-backed reconciliation has run. The
        # tombstones above don't survive a restart, so until then a terminal
        # first sighting may be an ending already announced (issue #257).
        self._booting = True

    def process(
        self,
        alerts: list[CAPAlert],
        *,
        scope_changed: bool = False,
        superseded_identifiers: frozenset[str] = frozenset(),
        fetched: bool = True,
    ) -> list[CAPAlert]:
        """Diff incoming alerts against previous poll.

        ``fetched`` says this reconciliation follows a fetch from the source, a
        poll or a backfill, rather than a stream rebuild with no network I/O.
        Only fetched reconciliations count toward the boot grace (issue #252).

        ``scope_changed`` says this reconciliation asked a *different question*
        than the last one — the tracker crossed a border, a zone was
        reconfigured, the marine toggle was flipped. Retention compares like
        with like, so it is suspended for that cycle: an alert missing because
        the user moved out of its area has not gone unobserved, it has gone out
        of scope, and holding it to its expiry would strand a warning from a
        place the user has left.

        Accepts the *unfiltered* normalized list so terminal-phase alerts
        (``cancel``/``expired``) can fire ``incident_removed`` with their
        true terminal phase (RFC §2.3) before being dropped from the
        returned active set. Alerts that disappear silently between polls
        are inferred as ``expired`` if their ``expires`` timestamp is in
        the past, otherwise ``cancel``.

        Each ending is announced once. A terminal record that stays in the feed
        is reconciled again every cycle, and every one of those reconciliations
        used to fire ``incident_removed`` (issue #145); the id is tombstoned
        instead, and a repeat sighting of the same ending is a no-op. An id that
        comes back *live* clears its tombstone and fires ``incident_created``,
        because a reissue is news and swallowing it is worse than a duplicate.

        The same ending can also reappear under a *different* id: a source may
        re-issue an already-ended record on a new revision (issue #185). The
        id-keyed tombstone above cannot recognise that, so a terminal alert
        whose ``references`` name the CAP identifier of an already-tombstoned
        ending is treated the same way — suppressed, and its own id and
        identifier folded into the tombstone so a third revision is caught too.

        Returns only the active alerts (``phase`` ∈ ``{new, update}``),
        with ``previous_phase`` and ``phase_changed`` set.
        """
        # Anything still parked from the last reconciliation goes out before
        # this one's events, so an alert's own events never reorder (#249).
        self._flush_deferred()
        self._transitions = 0

        incoming = {a.id: a for a in alerts}
        active: dict[str, CAPAlert] = {}
        result: list[CAPAlert] = []
        now = datetime.now(timezone.utc)

        # Age out tombstones before they are read, not after, so an ending the
        # store has stopped defending cannot suppress one more cycle on the
        # strength of when the last prune happened to run.
        tombstone_cutoff = now - TOMBSTONE_IDLE_TTL
        self._tombstones = {
            alert_id: seen
            for alert_id, seen in self._tombstones.items()
            if seen > tombstone_cutoff
        }
        self._tombstoned_identifiers = {
            identifier: seen
            for identifier, seen in self._tombstoned_identifiers.items()
            if seen > tombstone_cutoff
        }
        self._ended_on_absence = {
            alert_id: ended
            for alert_id, ended in self._ended_on_absence.items()
            if ended > tombstone_cutoff
        }

        # Build a lookup of previous-poll alerts by CAP <identifier> so that
        # cross-revision supersession can be detected via alert.references.
        # A list, not one alert: a provider that splits a message per region
        # tracks several entities under one identifier.
        prev_by_identifier: dict[str, list[CAPAlert]] = {}
        for tracked in self._previous.values():
            if tracked.identifier:
                prev_by_identifier.setdefault(tracked.identifier, []).append(tracked)
        # Predecessors a first sighting took over, announcing the change as
        # its own ``incident_updated`` (or removal).
        claimed: set[str] = set()

        for alert_id, alert in incoming.items():
            prev = self._previous.get(alert_id)
            terminal = alert.phase in ("cancel", "expired")

            if terminal:
                if alert_id in self._tombstones:
                    # This ending has already been announced and the source is
                    # still publishing the record. Refresh so the tombstone ages
                    # from the last sighting, not the first.
                    self._tombstone(alert_id, alert.identifier, now)
                    continue
                if any(
                    ref_id in self._tombstoned_identifiers
                    for ref_id in (alert.references or ())
                ):
                    # Same ending, re-issued under a new bilingual key (issue
                    # #185) — the id is unseen but the lineage isn't. Extend
                    # the tombstone to this revision without re-announcing.
                    self._tombstone(alert_id, alert.identifier, now)
                    continue
                if (
                    self._booting
                    and prev is None
                    and alert_id not in self._known_at_boot
                ):
                    # Terminal on the first fetch after a boot, and no entity
                    # from before it: either its ending was announced before
                    # the restart, or it began and ended while HA was down and
                    # was never announced as created. Neither owes a consumer a
                    # removal (issue #257). A known id still falls through, it
                    # was live before the restart and this is its ending, and
                    # so does a restored one (issue #350), whose record is in
                    # ``_previous`` and whose id has left ``_known_at_boot``.
                    self._tombstone(alert_id, alert.identifier, now)
                    continue
            else:
                # Live again after an ending. The alert left the tracked set when
                # it was terminated, so it is a new incident to us and takes the
                # ordinary first-sighting path below. The lineage it references
                # is no longer an ended one — clear it, or a later genuine
                # ending of the same lineage would be swallowed as a duplicate
                # of the ending this revival superseded.
                self._tombstones.pop(alert_id, None)
                for ref_id in alert.references or ():
                    self._tombstoned_identifiers.pop(ref_id, None)
                ended_at = self._ended_on_absence.pop(alert_id, None)
                if ended_at is not None:
                    _LOGGER.info(
                        "%s entry %s: alert %s (%s) is listed again %d min after "
                        "it left the feed and was ended as cancelled; the "
                        "source dropped a live alert, and it returns as a new "
                        "incident",
                        self._provider,
                        self._entry_id,
                        alert_id,
                        alert.event,
                        (now - ended_at).total_seconds() // 60,
                    )

            if prev is None:
                # Check for cross-poll supersession: this alert's <references>
                # may contain the CAP identifier of a previous-poll alert whose
                # bilingual key differed (e.g. polygon expanded between revisions).
                superseded_prev = _predecessor_of(
                    alert, prev_by_identifier, claimed, incoming
                )
                if superseded_prev is not None:
                    claimed.add(superseded_prev.id)
                    phase_changed = superseded_prev.phase != alert.phase
                    updated = replace(
                        alert,
                        previous_phase=superseded_prev.phase,
                        phase_changed=phase_changed,
                    )
                    if terminal:
                        self._tombstone(alert_id, alert.identifier, now)
                        self._fire_event(
                            EVENT_INCIDENT_REMOVED,
                            updated,
                            phase_changed=phase_changed,
                            changed_fields=[],
                        )
                        continue
                    self._fire_event(
                        EVENT_INCIDENT_UPDATED,
                        updated,
                        phase_changed=phase_changed,
                        changed_fields=self._changed_fields(superseded_prev, alert),
                        previous=superseded_prev,
                    )
                elif alert_id in self._known_at_boot and not terminal:
                    # Live before the restart and live now: a re-validation,
                    # not news. The entity already exists and picks up the
                    # fresh content on this cycle.
                    updated = replace(alert, phase_changed=False)
                else:
                    updated = replace(alert, phase_changed=True)
                    if terminal:
                        # First sight is already terminal — emit removed only.
                        self._tombstone(alert_id, alert.identifier, now)
                        self._fire_event(
                            EVENT_INCIDENT_REMOVED,
                            updated,
                            phase_changed=True,
                            changed_fields=[],
                        )
                        continue
                    self._fire_event(
                        EVENT_INCIDENT_CREATED,
                        updated,
                        phase_changed=True,
                        changed_fields=[],
                    )
            else:
                changed = self._changed_fields(prev, alert)
                phase_changed = prev.phase != alert.phase
                updated = replace(
                    alert,
                    previous_phase=prev.phase,
                    phase_changed=phase_changed,
                )
                if terminal:
                    self._tombstone(alert_id, alert.identifier, now)
                    self._fire_event(
                        EVENT_INCIDENT_REMOVED,
                        updated,
                        phase_changed=phase_changed,
                        changed_fields=changed,
                    )
                    continue
                if changed:
                    self._fire_event(
                        EVENT_INCIDENT_UPDATED,
                        updated,
                        phase_changed=phase_changed,
                        changed_fields=changed,
                        previous=prev,
                    )
            active[alert_id] = updated
            result.append(updated)

        # Set of all CAP identifiers referenced by incoming alerts. Used to
        # detect cross-poll supersession in the silent-disappearance loop.
        successors_by_ref: dict[str, list[CAPAlert]] = {}
        for alert in incoming.values():
            for ref_id in alert.references or ():
                successors_by_ref.setdefault(ref_id, []).append(alert)
        referenced_identifiers = set(successors_by_ref)
        # Supersession the caller can see but this list cannot. A revision whose
        # geometry moved off the user is dropped by the region filter before it
        # reaches here, so its ``references`` never appear in ``incoming`` — yet
        # the alert it replaces has genuinely been replaced, not gone unobserved,
        # and retaining it would strand it until its expiry. Empty for every
        # caller that holds no document set of its own.
        referenced_identifiers |= superseded_identifiers

        # Silent disappearance: provider dropped the alert without a Cancel
        # message. Retained or terminated according to the source's absence
        # policy; when terminated, the phase is inferred from ``expires``.
        for alert_id, prev in self._previous.items():
            if alert_id in incoming:
                continue
            # Superseded: a current-poll alert names this one in its
            # references. It leaves silently only when its hazard carries on,
            # either taken over by a first sighting that announced the change,
            # or covered by a successor over the same area. A sibling whose
            # region the revision dropped, or a revision that moved off the
            # user entirely, has ended here: announce it, never retain it.
            superseded = (
                bool(prev.identifier) and prev.identifier in referenced_identifiers
            )
            if superseded and (
                alert_id in claimed
                or any(
                    _covers(successor, prev)
                    for successor in successors_by_ref.get(prev.identifier, ())
                )
            ):
                continue
            if not superseded and not scope_changed and _retain_on_absence(prev, now):
                retained = replace(
                    prev,
                    stale=True,
                    last_confirmed=self._last_seen.get(alert_id, ""),
                    phase_changed=False,
                )
                active[alert_id] = retained
                result.append(retained)
                continue
            # Tombstoned like an announced ending: a source that drops a record
            # and later republishes it terminal — measured behaviour on the NAAD
            # feeds, which withdraw ended alerts and return them hours later —
            # would otherwise announce the same ending twice, once here and once
            # as a first sighting that is already terminal.
            self._tombstone(alert_id, prev.identifier, now)
            inferred = _infer_terminal_phase(prev, now)
            if inferred == "cancel" and not superseded and not scope_changed:
                self._ended_on_absence[alert_id] = now
            terminal_alert = replace(
                prev,
                previous_phase=prev.phase,
                phase=inferred,
                phase_changed=prev.phase != inferred,
            )
            self._fire_event(
                EVENT_INCIDENT_REMOVED,
                terminal_alert,
                phase_changed=terminal_alert.phase_changed,
                changed_fields=[],
            )

        self._reconcile_known_at_boot(incoming, now, fetched=fetched)
        if fetched:
            self._booting = False

        now_iso = now.isoformat()
        for alert_id in incoming:
            if alert_id in active:
                self._last_seen[alert_id] = now_iso
        self._last_seen = {
            alert_id: seen
            for alert_id, seen in self._last_seen.items()
            if alert_id in active
        }
        self._restored &= set(active)

        self._previous = active
        return result

    def restore(
        self, records: Mapping[str, Mapping[str, Any]], *, confirmed_at: str
    ) -> None:
        """Seed the store from the fields saved before the restart. Fires NOTHING.

        A restored record stands in ``_previous`` for the alert Home Assistant
        knew when it stopped, so the first reconciliation runs the steady-state
        path on it (issue #350): silent while it is live, the absence rule if
        it is missing, and either way the removal carries the severity and
        area a registry-only id cannot. The record holds only
        ``RECORD_FIELDS``, so a first sighting diffs on those alone: a severity
        or expiry that moved while HA was down is news, content we never had
        is not. It is marked ``stale`` until a reconciliation confirms it, with
        ``last_confirmed`` at ``confirmed_at``, and its id leaves
        ``_known_at_boot``, so the registry grace applies only to ids with no
        record.

        A record already past ``expires`` needs no path of its own. The first
        ``process()`` finds it absent and expired, or still published and
        terminal, and either branch removes it once with its fields and phase
        ``expired``. Nothing fires here, so a setup whose first fetch fails
        and retries, rebuilding the store each time, announces nothing twice.

        A record with no ``identifier`` is not seeded. Every provider's alerts
        carry one, so a record without one is a stand-in no feed will ever
        confirm: ECCC's metadata-only fallback before #370, which had no expiry
        either and so was retained indefinitely. Left out, it takes the
        registry path like an id with no record: one removal after the grace,
        and its entity goes.

        ``seeded_at_boot`` reports how many were seeded, for diagnostics.
        """
        self._seeded_count = 0
        for alert_id, record in records.items():
            if not record.get("identifier"):
                continue
            self._known_at_boot.pop(alert_id, None)
            seeded = replace(
                alert_from_record(alert_id, self._provider, record),
                stale=True,
                last_confirmed=confirmed_at,
            )
            self._previous[alert_id] = seeded
            self._last_seen[alert_id] = confirmed_at
            self._restored.add(alert_id)
            self._seeded_count += 1

    @property
    def seeded_at_boot(self) -> int:
        """How many records ``restore`` seeded, for diagnostics."""
        return self._seeded_count

    def _changed_fields(self, prev: CAPAlert, curr: CAPAlert) -> list[str]:
        """Allowlisted fields that differ, on the fields ``prev`` actually carries.

        A restored record (issue #350) is compared on ``RESTORED_DIFF_FIELDS``
        and stops being restored here: ``curr`` is the live content that
        replaces it in ``_previous`` at the end of this reconciliation.
        """
        if prev.id in self._restored:
            self._restored.discard(prev.id)
            return _diff_fields(prev, curr, RESTORED_DIFF_FIELDS)
        return _diff_fields(prev, curr)

    @property
    def transitions(self) -> int:
        """Events the last ``process`` fired or parked: the set changed iff > 0."""
        return self._transitions

    @property
    def boot_pending(self) -> frozenset[str]:
        """Pre-restart alert ids not yet seen or announced as ended.

        The sensor platform exempts these from removal, so the entity and the
        ``incident_removed`` event go on the same reconciliation.
        """
        return frozenset(self._known_at_boot)

    def _reconcile_known_at_boot(
        self, incoming: dict[str, CAPAlert], now: datetime, *, fetched: bool
    ) -> None:
        """Announce the pre-restart alerts that ended while HA was down (#250).

        Every id seen this cycle has been handled above, live or terminal, so
        it leaves the set. What remains on the second fetched reconciliation is
        an alert the registry knew and upstream no longer publishes. Stream
        rebuilds don't count (issue #252): on ECCC the first one lands within a
        minute of boot, and the backfill that seeded the set is known to drop
        live alerts, so only another fetch can say one is really gone.

        The registry holds the id and the entity's name, so the removal carries
        ``event`` and nothing else of the content: phase ``cancel``, severity
        ``unknown``, no ``area_desc``, no ``removal_reason``. Honest about what
        is known, which is that it ended while we were not looking.
        """
        if not self._known_at_boot:
            return
        for alert_id in incoming:
            self._known_at_boot.pop(alert_id, None)
        if not fetched:
            return
        self._reconciliations += 1
        if self._reconciliations < 2:
            return
        for alert_id, event in sorted(self._known_at_boot.items()):
            self._tombstone(alert_id, "", now)
            self._fire_event(
                EVENT_INCIDENT_REMOVED,
                CAPAlert(
                    id=alert_id,
                    provider=self._provider,
                    event=event,
                    phase="cancel",
                    severity_normalized="unknown",
                ),
                phase_changed=True,
                changed_fields=[],
            )
        self._known_at_boot.clear()

    def _tombstone(self, alert_id: str, identifier: str, now: datetime) -> None:
        """Record an announced ending under both its id and its CAP identifier.

        The id defends against the same revision reappearing (issue #145); the
        identifier defends against the *next* revision re-announcing the same
        ending under a fresh bilingual key (issue #185). ``identifier`` may be
        empty for a provider that doesn't carry one, in which case only the
        id-keyed defence applies.
        """
        self._tombstones[alert_id] = now
        if identifier:
            self._tombstoned_identifiers[identifier] = now

    def _fire_event(
        self,
        event_type: str,
        alert: CAPAlert,
        *,
        phase_changed: bool,
        changed_fields: list[str],
        previous: CAPAlert | None = None,
    ) -> None:
        """Fire an HA event matching RFC §2.3 (schema documented in docs/events.md).

        ``entry_id``, ``area_desc``, ``removal_reason``, ``superseded_by`` and
        ``previous_severity`` are project extensions not in the RFC.

        ``previous`` is the record the alert is being compared against, passed
        for ``incident_updated`` so the payload can say where the severity
        came from (issue #280): the entity's state machine holds the old value
        only for as long as the event happens to fire before the entity's
        write, which nothing promises.
        """
        self._transitions += 1
        payload: dict[str, Any] = {
            "entry_id": self._entry_id,
            "incident_id": alert.id,
            "event": alert.event,
            "severity": alert.severity_normalized,
            "phase": alert.phase,
            "phase_changed": phase_changed,
            "changed_fields": changed_fields,
            "area_desc": alert.area_desc,
        }
        if event_type == EVENT_INCIDENT_UPDATED and previous is not None:
            payload["previous_severity"] = previous.severity_normalized
        if event_type == EVENT_INCIDENT_REMOVED:
            reason = _removal_reason(alert)
            if reason:
                payload["removal_reason"] = reason
            if reason == REMOVAL_REASON_SUPERSEDED:
                successor = _superseded_by(alert)
                if successor:
                    payload["superseded_by"] = successor
        entity_id = self._lookup_entity_id(alert.id)
        if entity_id is not None:
            payload["entity_id"] = entity_id
        elif self._defer_until_registered and event_type != EVENT_INCIDENT_REMOVED:
            # First sighting: the entity is added by the sensor platform after
            # this reconciliation returns. Park the event until it registers
            # (issue #249). A removal is never parked — either the entity exists
            # and the lookup above found it, or the first sighting was already
            # terminal and no entity will ever be created for it.
            self._deferred[alert.id] = (event_type, payload)
            return

        self._fire(event_type, payload)

    def release(self, alert_id: str, entity_id: str) -> None:
        """Fire the events parked for ``alert_id`` now that its entity exists.

        Called by the alert entity once Home Assistant has added it and written
        its first state, so a bus listener that reads ``states.get(entity_id)``
        in response finds the alert's attributes there (issue #249). A no-op
        for an alert with nothing parked, which is every entity restored from
        the registry at boot.
        """
        parked = self._deferred.pop(alert_id, None)
        if parked is None:
            return
        event_type, payload = parked
        payload["entity_id"] = entity_id
        self._fire(event_type, payload)

    def _flush_deferred(self) -> None:
        """Fire whatever ``release`` never came for, a reconciliation late.

        The entity's ``async_added_to_hass`` is the normal release and it does
        not run for every registered entity: Home Assistant creates the
        registry entry and then aborts the add when the entity is disabled or
        its entity_id is already taken, and under streaming a heartbeat can
        reconcile again before the add task has finished. So the lookup is
        re-run here rather than firing bare — the entity is usually registered
        by now, and the key is only omitted when it genuinely never was.
        """
        deferred, self._deferred = self._deferred, {}
        for alert_id, (event_type, payload) in deferred.items():
            entity_id = self._lookup_entity_id(alert_id)
            if entity_id is not None:
                payload["entity_id"] = entity_id
            self._fire(event_type, payload)


def _removal_reason(alert: CAPAlert) -> str:
    """Why this alert went away, or "" when the provider never said (issue #108).

    ``phase`` alone collapses two different endings: an ECCC watch upgraded to a
    warning ends the same way an all-clear does, and a consumer paying per
    message cannot tell that the successor's ``incident_created`` is already
    carrying the news. The distinction survives on ``lifecycle_status``, which
    the source's convention entry maps to a neutral reason.

    Deliberately independent of the terminal ``phase``: ``transitioned_out``
    documents are issued with ``expires`` at or before ``sent``, so most of them
    normalize to ``expired`` rather than ``cancel`` — gating this on ``cancel``
    would drop the reason in exactly the upgrade case it exists for.

    Reasons are scoped to the source that published the token, like the terminal
    set they are keyed by: a provider that publishes no lifecycle vocabulary
    cannot be labelled with another's.
    """
    if not alert.lifecycle_status:
        return ""
    conventions = conventions_for(alert.provider, alert.sender)
    return conventions.lifecycle_removal_reasons.get(alert.lifecycle_status, "")


def _superseded_by(alert: CAPAlert) -> str | None:
    """The successor's CAP identifier for a superseded ending, or None (issue #190).

    Only called once ``_removal_reason`` has already resolved to
    ``REMOVAL_REASON_SUPERSEDED`` for this alert's source. The extraction
    itself is the source's own convention hook — ECCC's reads the
    ``Transitioned_Out_CAP_Reference`` CAP parameter — so a source with no
    such hook, or whose hook cannot parse this particular ending, publishes
    nothing rather than a guess.
    """
    conventions = conventions_for(alert.provider, alert.sender)
    if conventions.superseded_by is None:
        return None
    return conventions.superseded_by(alert)


def _diff_fields(
    prev: CAPAlert,
    curr: CAPAlert,
    fields: tuple[str, ...] = CHANGED_FIELDS_ALLOWLIST,
) -> list[str]:
    """Return allowlisted field names whose values differ between prev/curr."""
    return [name for name in fields if getattr(prev, name) != getattr(curr, name)]


def _retain_on_absence(alert: CAPAlert, now: datetime) -> bool:
    """Whether an alert missing from this reconciliation should be kept.

    Absence is an observation, not an announcement. Two sanctioned endpoints of
    one national feed have been measured disagreeing about which alerts are
    live (RFC §2.5), and NWS never publishes a cancellation to the endpoint the
    provider polls — cancellations land on a different one entirely, which is
    why the NWS provider fetches them separately. So an alert vanishing between
    reconciliations means either "it ended" or "we failed to see it", and
    nothing in the observation itself distinguishes them.

    Retaining costs a stale warning until its published expiry. Terminating
    costs a live hazard silently cleared from the dashboard, followed by a
    *new* incident when the feed recovers, because an id that left the tracked
    set comes back unrecognized — the history fragmentation of RFC §1.2,
    self-inflicted. The second is worse, so absence alone does not terminate.

    The one thing that makes absence itself authoritative is the source's
    declared convention: ``ABSENCE_ENDS`` says withdrawing a record is
    genuinely how this source announces the end. It is a property of the
    source's contract, not of any one message, which is why an alert that
    merely *omits* ``expires`` is not terminated on that basis alone.

    **Retention requires an exit.** Keeping an alert is only safe if something
    can eventually end it, and an alert with no expiry has ruled out the
    obvious candidate. Two others remain, both declared in the convention
    table: a terminal vocabulary the source publishes
    (``lifecycle_removal_reasons``), or a provider that goes and fetches
    terminations the active feed omits (``discovers_terminations``). With
    none of the three, retention has no way to end and the entity would
    outlive the hazard by an unbounded margin — so absence stays authoritative
    for exactly that case.

    This is not hypothetical. Across 113 WMO authorities serving CAP, 20 of
    510 ``<info>`` blocks published no ``<expires>`` at all, and for two of
    them — Macao and Curaçao — it was every single alert, with nothing in the
    RSS envelope to fall back on. WMO declares no terminal vocabulary and has
    no termination lookup, so retaining those would have meant entities that
    never go away for whole countries. Deriving the rule from the table rather
    than naming those senders keeps it true for the next such source.

    Resolved per sender, not per provider, because sender-scoped convention
    entries *replace* the provider's (see ``conventions_for``) and a dialect
    must be able to carry its own absence policy.
    """
    conventions = conventions_for(alert.provider, alert.sender)
    if conventions.absence_policy != ABSENCE_RETAIN:
        return False
    expires_at = _parse_iso(alert.expires)
    if expires_at is not None:
        return now < expires_at
    return bool(conventions.lifecycle_removal_reasons) or (
        conventions.discovers_terminations
    )


def _covers(successor: CAPAlert, prev: CAPAlert) -> bool:
    """Whether ``successor`` carries on ``prev``'s area: same text or a shared code."""
    if prev.area_desc and successor.area_desc == prev.area_desc:
        return True
    prev_codes = {(s, c) for s, codes in prev.geocodes.items() for c in codes}
    return any(
        (scheme, code) in prev_codes
        for scheme, codes in successor.geocodes.items()
        for code in codes
    )


def _predecessor_of(
    alert: CAPAlert,
    prev_by_identifier: Mapping[str, list[CAPAlert]],
    claimed: set[str],
    incoming: Mapping[str, CAPAlert],
) -> CAPAlert | None:
    """The tracked alert a first sighting supersedes, or None.

    Among the tracked alerts its references name, prefer one not already
    claimed or still published, then one over the same area. With one
    entity per region under a single identifier, the first match would pair
    the new alert with whichever sibling happened to be listed first.
    """
    candidates = [
        prev
        for ref_id in alert.references or ()
        for prev in prev_by_identifier.get(ref_id, ())
    ]
    if not candidates:
        return None
    return min(
        candidates,
        key=lambda prev: (
            prev.id in claimed or prev.id in incoming,
            not _covers(alert, prev),
        ),
    )


def _infer_terminal_phase(alert: CAPAlert, now: datetime) -> str:
    """Infer a terminal phase for an alert that vanished between polls.

    ``expired`` if the alert's ``expires`` timestamp is in the past,
    otherwise ``cancel`` (the provider dropped the record without a Cancel
    message — treat as an implicit cancel).
    """
    expires_at = _parse_iso(alert.expires)
    if expires_at is not None and now >= expires_at:
        return "expired"
    return "cancel"


def _parse_iso(value: str) -> datetime | None:
    """Parse an ISO 8601 timestamp; return ``None`` on failure."""
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt
