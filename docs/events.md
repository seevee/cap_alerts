# HA Bus Events

The integration fires three event types on the Home Assistant event bus.
Event names match the RFC §2.3 `incident_*` contract.

| Event | Fires when |
| :-- | :-- |
| `incident_created` | The store sees an alert ID for the first time. |
| `incident_updated` | An existing alert's allowlisted fields (see `changed_fields` below) differ from the previous poll, **or** a new alert's `<references>` points to a previous-poll alert (cross-poll supersession — the new alert is considered an update even though its `id` is new). |
| `incident_removed` | An alert moves to a terminal phase (`cancel` / `expired`). Fires once per ending, however long the terminal record stays in the feed — see *One `incident_removed` per ending* below. Disappearing from the feed is **not** by itself enough — see *Absence is not termination*. |

## Payload schema

| Key | Type | RFC | Notes |
| :-- | :-- | :-- | :-- |
| `incident_id` | `str` | §2.3 | Stable lifecycle-aware alert id. |
| `event` | `str` | §2.3 | Human-readable event name (e.g. `"Severe Thunderstorm Warning"`). |
| `severity` | `str` | §2.3 | Normalized: `extreme` / `severe` / `moderate` / `minor` / `unknown`. |
| `phase` | `str` | §2.3 | Current phase: `new` / `update` / `cancel` / `expired`. On `incident_removed`, carries the terminal phase. |
| `phase_changed` | `bool` | §2.3 | `True` on first sighting, or when `phase` differs from the previous poll. |
| `changed_fields` | `list[str]` | §2.3 | Allowlisted fields that changed since the previous poll: `headline`, `description`, `instruction`, `severity_normalized`, `phase`, `expires`, `ends`, `area_desc`. Empty on creation and on silent-disappearance removal. |
| `entity_id` | `str` | §2.3 | Present whenever the alert has an entity: `incident_created` and `incident_updated` fire once it is registered. Omitted only on an `incident_removed` for an alert that never had one (first sighting already terminal). See *`entity_id` is always there* below. |
| `entry_id` | `str` | extension | Config entry id. Useful when a Home Assistant install has multiple CAP Alerts entries (e.g. two NWS zones). Not in the RFC. |
| `area_desc` | `str` | extension | Human-readable area description, denormalized onto the event for convenience. Not in the RFC. |
| `removal_reason` | `str` | extension | Why the alert went away: `superseded` or `ended`. Fires on `incident_removed` only, and **omitted** whenever the provider gave no recognized reason. See below. Not in the RFC. |
| `superseded_by` | `str` | extension | The successor's CAP identifier, when `removal_reason` is `superseded` **and** the source published a parseable reference to it. Omitted otherwise — including most `superseded` removals today. See below. Not in the RFC. |
| `previous_severity` | `str` | extension | The normalized severity before this update, on `incident_updated` only, whether or not it changed. Reading the entity's state instead works only while the event happens to fire before the entity's write, which nothing promises. Added for the escalation trigger (issue #280). Not in the RFC. |

`previous_phase` is **not** on the event payload. Consumers can reconstruct
it when `phase` appears in `changed_fields`: the previous phase was whatever
`phase` is now minus the transition.

### `entity_id` is always there

The store diffs a poll inside the coordinator's refresh, and the sensor
platform adds the entities for new alerts afterwards. Firing from the diff
meant every `incident_created` ran its registry lookup before there was
anything to find, so the key was missing on every creation in normal operation
(issue #249). Creations, and the `incident_updated` a cross-poll supersession
fires for an alert with a new id, now wait in the store until the entity is
added and fire from the entity itself.

They fire *after* the entity's first state write. A bus listener can read
`states.get(entity_id)` on the event and find the alert's attributes, which is
what a pop-up that wants `description` or `instruction` needs.

Two things follow for ordering. Within one poll, removals can now land before
creations. An alert's own events never reorder: anything still waiting at the
next poll fires first, ahead of that poll's events. That late fire is the
fallback for an entity Home Assistant registered but never added (one disabled
in the registry, say); it re-runs the lookup, so the key is there when the
registry has an entry and omitted only when it genuinely never did.

### MeteoFrance episodes

The payload schema is unchanged, but the *cadence* differs for MeteoFrance
alerts, whose forecast days are merged into one episode entity (see
*architecture.md → MeteoAlarm → Identity*). An episode gaining a day surfaces as
`incident_updated` with `expires` in `changed_fields` — where the previous
behaviour was an `incident_created` for a whole new entity each day. An episode
losing its earliest finished day keeps its id and usually also fires
`incident_updated`: the dominant-day tie-break prefers the earliest day, so
when that day finishes the content flips to the next day's
`headline`/`description` (and `severity_normalized` falls if the finished day
was the more severe one). The roll-off passes without an event only when the
surviving day already supplied the content — `onset` moves, but it is not an
allowlisted field. Once the *whole* episode has finished, the provider drops
it, so it reaches the store as a silent disappearance and fires
`incident_removed` with the inferred terminal phase `expired`.

## Absence is not termination

An alert missing from a poll used to fire `incident_removed` immediately. It no
longer does, because absence is an observation rather than an announcement, and
the two ways it can be wrong are not symmetric. Retaining an alert that really
ended shows a stale warning until its published expiry. Removing one that is
still live clears a hazard from the dashboard and then re-creates it as a *new*
incident when the feed recovers, since an id that left the tracked set comes
back unrecognized — fragmenting exactly the history this integration exists to
keep continuous.

The rule now, in order:

1. The provider signalled termination (`lifecycle_status`, VTEC `CAN`,
   `msgType=Cancel`) → removed, with `removal_reason` where the source supplies
   one.
2. `expires` has passed → removed, `phase: expired`.
3. Otherwise the alert is **retained**, flagged `stale: true` with
   `last_confirmed` recording when it was last seen, and no event fires.

Two things end retention early, and both are properties of the query or the
source, never of a single message. A source can declare — in the integration's
convention table — that withdrawing a record is genuinely how it announces an
ending (`ABSENCE_ENDS`); for such a source absence terminates immediately.
MeteoAlarm is that source: its feeds drop a cancelled warning but never list
the Cancel. An alert ended because it left the feed before its `expires`, on
any source, that is then listed again was a false all-clear. The integration
logs it at info level, naming the alert, so set
`custom_components.cap_alerts.store: info` under `logger:` to see it; the
return itself is an ordinary `incident_created`. And
a change of *scope* — the tracker crosses a border, a zone is reconfigured,
the marine filter is toggled — suspends retention for that cycle, because
those alerts have gone out of scope rather than unobserved.

An alert carrying no `expires` is the interesting case, because time can no
longer end it. **Retention requires an exit**, so such an alert is retained
only when something else can: a source that publishes a terminal vocabulary
(ECCC's `Alert_Location_Status`), or a provider that fetches the terminations
its active feed omits (NWS, above). With neither, absence stays authoritative
and the alert is removed as before — otherwise the entity would outlive the
hazard indefinitely.

This is measured, not theoretical. Of 113 WMO authorities serving CAP, 20 of
510 `<info>` blocks published no `<expires>` at all, and for Macao and Curaçao
it was *every* alert, with nothing in the RSS envelope to fall back on. WMO
declares no terminal vocabulary and fetches no terminations, so retaining
those would have left entities that never go away for whole countries.

For NWS specifically, the provider now fetches cancellations separately.
Cancellations are published as VTEC `CAN` products but never appear on
`/alerts/active`: 101 of 101 in a measured six-hour national window were absent
from it. So a cancelled NWS alert terminates in the cycle it was cancelled,
with a real provider signal, rather than waiting for its expiry.

**For consumers:** an alert going `stale` fires nothing, so an automation that
keys on `incident_removed` will not see it. If you render alerts, check `stale`
and mark them; if you notify on removal, nothing changes.

## Terminal-phase semantics on `incident_removed`

The removal event always carries a terminal `phase`:

- `cancel` — the provider explicitly cancelled (e.g. NWS VTEC `CAN`,
  ECCC `msgType=Cancel`), **or** the alert disappeared from the feed
  before its `expires` timestamp. In the second case the integration
  infers cancel because "the provider dropped it" is functionally the
  same as an explicit cancel for automation purposes.
- `expired` — the alert's `expires` timestamp is in the past. Reached
  either by a live alert aging past its end time, or by silent
  disappearance after the timestamp passed. An NWS alert the feed still
  lists gets six hours past `expires`, or until `ends` if that comes first:
  the active feed keeps a product listed until the office's follow-up
  lands, and retiring it at `expires` removed the alert and created it
  again minutes later (#470). A message whose VTEC action is `UPG` or
  `CAN` gets no such time: it says the event is over for its area, and
  NWS can list an upgraded watch for a day.

This is a departure from earlier builds, which emitted the
*previous* phase (typically `new` or `update`) on removal. Automations
that keyed off `phase` on removal to distinguish cancel from expired
now get that information directly on the payload.

## One `incident_removed` per ending

An ending is announced once, no matter how long the source keeps publishing the
record that announced it.

This needs saying because feeds routinely do keep publishing it. ECCC leaves an
ended alert in the feed for up to 48 h, and any alert still listed past its
`expires` is terminal on arrival for the same reason. Every reconciliation sees
that record — once per scan interval while polling, once per ~60 s heartbeat on
ECCC streaming — and each one used to fire its own `incident_removed`, tens of
identical events for one alert (issue #145). The store now remembers the ids it
has announced as removed and treats a repeat sighting of the same ending as a
no-op.

**A reissue still fires.** The memory is cleared the moment the id turns up
non-terminal again, so an alert that comes back live fires `incident_created` and
can later fire a second `incident_removed`. Feeds do reissue, and suppressing
that would be worse than the duplicate it prevents.

**The same ending can also come back under a different id.** ECCC has been
observed re-issuing an already-ended record on a fresh revision — a new
bilingual key, since `sent` is a key input — with the new document's CAP
`<references>` naming the one just announced (issue #185). The store follows
that lineage, not just the id, so this is a no-op too; only a genuinely new
ending, or one that went live again first, fires its own `incident_removed`.

**Consumers should still be idempotent.** The memory ages out after 48 h with
no sighting, sized to what the NAAD host-gap probe measures for a record
dropping out of a feed and returning (~21 h at the worst observed). A record
that returns terminal after a longer gap fires one more removal for an alert an
automation may already have archived. A restart clears the memory too, but the
first fetch after a boot covers that case, see below.

## A restart re-validates, it does not re-announce

The store is in-memory, so a restart empties it. Two things survive it. The
entity registry holds the alert ids under an entry's unique_id prefix, which
are exactly the set it knew before the boot (issue #250). And since 0.8.0 a
restore file per entry (`.storage/cap_alerts.<entry_id>`, issue #350) holds,
for each live alert, the handful of lifecycle fields a removal payload and the
absence rule read: `event`, `severity`, `area_desc`, `phase`, `expires`,
`identifier` and `sender`. Not the content: headline, description and geometry
come back with the first fetch, and persisting them is what RFC §2.5 argues
against. The file is written when the set changes, coalesced over ten seconds,
and once at unload and at shutdown; a quiet entry never creates one.

The store seeds itself from both at construction and treats the first
reconciliation after a boot the way RFC §2.5 describes: as a re-validation of
what was already known, not a cold start. The same applies to a reload, which
a reconfigure or the ECCC streaming toggle triggers, since that rebuilds the
store too. Cheap options such as the poll interval are applied in place and
don't reach this path.

**An alert with a record runs the steady-state rules at once.** Its record
stands in for the alert HA knew when it stopped, so the first reconciliation
treats it as a known alert, with the absence rule and the removal payload it
would have had without the restart.

| Record at boot | Upstream | Fires |
| :-- | :-- | :-- |
| Held | Live, same fields | Nothing. The entity picks up the fresh content |
| Held | Live, a kept field moved | `incident_updated`, `changed_fields` limited to the kept fields (a severity that moved while HA was down is news; a headline is not, it was never compared) |
| Held | Absent, before `expires` | Nothing. Retained `stale` to its expiry, as in steady state |
| Held | Absent, past `expires` or on a source where absence ends | `incident_removed` on the first reconciliation, with the real `severity`, `area_desc` and `event`, phase `expired` or `cancel` |
| Held | Terminal | `incident_removed` once, with its fields |
| Held | A successor revision names its `identifier` in `references` | `incident_updated` for the successor, the record leaves silently |

A reconfigure or a tracker move across the restart changes the scope, and the
file carries the scope it was written under, so retention is suspended on that
first cycle and an out-of-scope alert is removed with its fields rather than
stranded to its expiry.

**An id with no record keeps the registry path.** That is the first boot after
upgrading to 0.8.0, an entry whose file was lost or unreadable, and any alert
the file predates:

| Id at boot | Upstream | Fires |
| :-- | :-- | :-- |
| Not in registry | Live | `incident_created` |
| In registry | Live | Nothing. The entity picks up the fresh content |
| In registry | Still absent on the second reconciliation | `incident_removed` |
| In registry | Terminal | `incident_removed` |
| Not in registry | Terminal on the first fetch | Nothing |

A core update therefore no longer re-announces every live alert, and an alert
that ended while HA was down is announced as ended rather than dropped silently.

**A registry-only removal carries almost no content.** The registry keeps the
id and the name the entity was registered with, which is the alert's `event`,
and nothing else. So the payload usually has `event`, always has `phase: cancel`
and `severity: unknown`, and has `area_desc` empty and `removal_reason` omitted.
`event` is empty when HA blanked the registered name, which it does if the
entity was re-added while its alert was absent from the first reconciliation
after an earlier boot and never re-registered since. `entity_id` is present,
because the entity is still registered when the event fires; the sensor platform
removes it on the same reconciliation, afterwards. An automation that composes a
message from `area_desc` or `description` should expect both to be missing here.
The logbook reads this shape (`severity: unknown`, no `area_desc`, no
`removal_reason`) as "removed" rather than "cancelled", since nobody saw a
withdrawal (issue #321).

**Absent twice means ended, for a registry-only id.** One missing
reconciliation is the grace the sensor platform already grants a restored
entity, so the store waits for the same second sighting before it announces. An
alert that turns up live on either of those reconciliations fires nothing at
all. An alert with a record needs no grace: its `expires` says whether absence
is an ending.

**Terminal and unknown on the first fetch is old news** (issue #257). An ended
alert's entity is removed when it ends, so the registry can't say its ending was
already announced, and ECCC keeps ended records in the feed for up to 48 h. The
store reads such a record as either an ending announced before the restart or an
alert that began and ended while HA was down, and never fired `incident_created`.
Neither owes a consumer a removal, so it's remembered as ended and fires
nothing. Stream rebuilds before that first fetch are treated the same way. From
the first fetch on, a first sighting that is already terminal fires its one
`incident_removed` as usual.

## `removal_reason` on `incident_removed`

`phase` says *when* an alert ended relative to its published `expires`;
it does not say *why*. Two endings that a consumer must treat differently
look identical under `phase` alone — an all-clear, and an alert being
replaced by another one covering the same area. `removal_reason` carries
that distinction when the provider published it:

| Value | Meaning |
| :-- | :-- |
| `superseded` | The area moved to a **different** alert (an ECCC watch upgraded to a warning, say). The successor arrives as its own document and fires its own `incident_created`, so an automation with a message budget can skip this removal — the creation carries the same news. |
| `ended` | The alert stood down for this area. |

**Omitted when unknown.** The key is absent unless the provider gave a
reason the integration recognizes. That covers a silent disappearance, a
plain `msgType=Cancel`, an alert simply reaching its `expires`, and every
provider that publishes no lifecycle vocabulary at all — today that is
all of them except ECCC, whose `Alert_Location_Status` parameter supplies
the tokens (`ended`, `cancelled`, `transitioned_out`), and TWC, which marks
a `Tsunami Cancellation` bulletin `cancelled`. Absence means "no signal", never
"not superseded"; `phase` alone is all that is known in that case.

**Independent of `phase`.** Both values pair with either terminal phase,
so read them as separate axes:

| `phase` | `removal_reason` | Reading |
| :-- | :-- | :-- |
| `cancel` | `ended` | Stood down before its published expiry. |
| `cancel` | `superseded` | Replaced before its published expiry. |
| `cancel` | *(absent)* | Ended early with no stated reason — a silent disappearance, or a plain `msgType=Cancel`. |
| `expired` | `ended` | Stood down, and the announcement was processed after its `expires` had already passed — poll latency, or a backfill after a streaming disconnect. |
| `expired` | `superseded` | Replaced, and the replaced revision was issued at or past its own `expires` — the usual shape for ECCC `transitioned_out`, whose documents carry `expires ≈ sent`. |
| `expired` | *(absent)* | Ran to its published expiry. |

**Scope.** `superseded` speaks for the area group the entity represents,
not for the whole CAP document: one document can end over one region
while staying live over another (see *architecture.md → ECCC →
Area-group selection*). It is not an all-clear for a neighbouring area.

## `superseded_by` on `incident_removed` (ECCC only)

`removal_reason: superseded` says an alert was replaced, but not by what —
`incident_id` is not on the payload, and until issue #190 that was all a
consumer could learn from the removal itself. It turns out CAP `<references>`
never carries the answer: watch and warning are separate chains at ECCC, so a
successor never references the alert it replaces and is never referenced back
(confirmed 2026-09-02 on a 4-day `alertsarchive.pelmorex.com` sample). What
does carry it is a CAP-CP parameter, `Transitioned_Out_CAP_Reference`, present
on every `transitioned_out` area group measured (27/27) and cross-chain by
design: it names the successor's own CAP `<identifier>`, which a consumer
correlates against the successor entity's `identifier` attribute — not a new
lookup path.

**This dangles more often than not.** Of the 27 measured targets, 18 never
appeared on NAAD — not in the archive, not at the constructed per-alert CAP
URL. Whether ECCC publishes those elsewhere or drops them before publication
is unknown. A dangling reference is not a malformed message: `superseded_by`
is a hint that the successor *may* exist under that identifier, not a
guarantee its entity will ever be found.

**Omitted, not `null`.** The key is present only when `lifecycle_status` is
`transitioned_out` *and* the parameter parses; every other ending — including
ECCC's own `ended`/`cancelled` — and every non-ECCC provider carries no such
key, the same contract as `removal_reason`.

**Unverified on the reporter's motivating case.** All 27 measured transitions
were marine squall→squall, one thunderstorm, and one heat — none a
watch→warning upgrade, and the reporter says that pairing essentially doesn't
happen at ECCC in practice (watches tend to stay up beside warnings). The
field ships without ever having been observed on the case it was requested
for.

## Cross-poll supersession

For any source that publishes `<references>`, an `incident_removed` event is **not** fired when a disappearing alert's CAP `<identifier>` appears in any incoming alert's `references` list. In that case, `incident_updated` is fired for the incoming alert, and `incident_removed` is suppressed. This correctly models a revision chain (NEW → UPDATE) across poll boundaries without spurious removal events.

The CAP `<identifier>` used for this lookup is distinct from `incident_id` (the bilingual lifecycle hash). When a revision shifts the bilingual key inputs (e.g. the alert polygon expands), the UPDATE gets a new `incident_id`; the `<references>` link is the signal that connects it back to the previous poll's alert.

## ECCC — CAP-body fields now populated

Every CAP-1.2 field is provider-supplied for ECCC alerts: `identifier`, `sender`, `sender_name`, `sent`, `effective`, `onset`, `expires`, `headline`, `description`, `instruction`, `references`, `category`, `scope`. The `event` field uses the title-case form from the CAP body (e.g. `"Freezing Drizzle Advisory"` instead of the lowercase Atom category term). ECCC CAP-CP `<eventCode>` blocks flow through `parameters` under their `valueName` key (e.g. `parameters["profile:CAP-CP:Event:0.4"] == "freezing-drizzle"`), the same slot NWS uses for its `NationalWeatherService` and `SAME` codes.

## `unique_id` vs. RFC §2.2

RFC §2.2 specifies `unique_id` as the provider's stable lifecycle hash
(raw VTEC, raw composite). The integration uses:

```
unique_id = f"{entry_id}_{provider}_{alert_id}"
```

This is an **intentional deviation**. Home Assistant requires
`unique_id` values to be globally unique across all config entries for
a given platform. Two config entries against the same provider —
say, two overlapping NWS zone groups in the same install — would
produce identical raw lifecycle hashes for alerts that cover both
zones. Prefixing with `entry_id` keeps them distinct.

The lifecycle hash itself (what the RFC calls `unique_id`) is exposed
as `incident_id` on event payloads and as the `id` attribute on alert
entities, so consumers cross-referencing the RFC can use that value
directly from either surface.

## Activity and the logbook (issue #310)

Activity shows none of the integration's state changes but one. Logbook
keeps a state row only when the old state and the new one both exist and
differ, so an alert entity's first state and its removal never appear. And
logbook treats a sensor with a state class, or a device class it does not
know to be non-numeric, as *continuous* and shows no rows for it at all:
that is the count sensor (state class `measurement`) and every alert entity
(the custom `incident` device class) for as long as it exists. The
last-updated sensor, a timestamp, is the one entity whose changes Activity
lists, and it moves only when the alert set changes (issue #323): a cycle on
which an alert was issued, updated or ended. So every row it writes sits next
to an event row, and a poll that changes nothing writes none. The poll time
is the count sensor's `last_reported`, which advances on an unchanged write
with no row in Activity or the recorder. Read it from a template or the
`state_reported` event: core caches a state's JSON and an unchanged write
updates `last_reported` in place without refreshing it, so the REST and
websocket state, and so the frontend, keep the value from the last real
change. The diagnostics download has the same time as `last_success`. A
failed poll shows as `unavailable`. An alert entity can get a single row once it is gone and logbook can
no longer tell what it was: an `unknown` it may write on the cycle that
removes it, depending on which listener runs first, named by entity id since
the registry no longer holds its name. It carries no context.

The three events are the record of the lifecycle, and the integration ships
a `logbook.py` platform describing them. Each row is named the way the alert
entity is (device name, then event), links to the entity through
`entity_id`, and reads:

| Event | Row |
| :-- | :-- |
| `incident_created` | `CAP Alerts NWS Winter Storm Warning issued (severe)`; the severity is dropped when `unknown`. |
| `incident_updated` | `… updated (severity, expires)`, listing `changed_fields`; bare `updated` when the list is empty. |
| `incident_removed` | `… superseded` or `… ended` from `removal_reason`; without one, `… cancelled` or `… expired` from `phase`. A removal announced from the registry after a restart (severity `unknown`, no `area_desc`) reads `… removed`: nobody saw a withdrawal (issue #321). |

The device name comes from the entry at read time, so rows of a deleted entry
show the event alone, and a removal announced from the registry with no
`event` (see above) shows the device name alone.

**One context per cycle.** Activity's "What happened" line resolves a state
change to the first row logbook saw with the same context, hidden rows
included. Each reconciliation mints one `Context`; the events fired from the
diff carry it, and so does the one write Activity will show, the last-updated
sensor's. So on a cycle that ended or revised an alert, the last-updated row
reads "triggered by CAP Alerts NWS Wind Warning ended". A write Activity
hides takes no context at all, the count sensor's and the alert entities':
listeners run in no order Home Assistant promises, and a hidden write made
first would be the origin a visible row is traced to. A quiet poll writes no
row at all, since the timestamp only moves when the set changes. A failed
refresh and a stream connect or disconnect begin cycles of their own, so an
`unavailable` write never traces to the last good cycle's events.

**`incident_created` is the exception.** It fires after the entity it names
has written (see *`entity_id` is always there*), which is after the
timestamp's write. Shared, logbook would take that as the cause of the
alert's issue. It fires under a context of its own instead, with no parent,
so on a cycle that only added alerts the event row and the last-updated row
both read as uncaused.

**A refresh button press lends the cycle its context.** The service call's
context goes with the request, and the next cycle adopts it: its writes and
diff-time events carry the press's context, and the `incident_created` it
fires names it as `parent_id`. The dialog then reads "triggered by action
button.press" with the user's name, on the last-updated change and on the
alert's issue alike. The lent context is spent once used; the next poll is
anonymous.

## The triggers read these events (issue #280)

Five of the six automation triggers the integration ships (`incident_arrived`,
`incident_updated`, `incident_escalated`, `incident_downgraded`, `incident_ended`) are listeners on these events with a
target and a severity threshold in front, nothing more. Same signal, same
timing, same payload on `trigger`. What they add is the Add trigger dialog,
device / area / label targets that pick up alert entities as they register,
and an ordinal threshold without a template condition. Core's entity-state
trigger helper was not an option: it fires on a change from a previous state,
and an alert that arrives severe has none, so it can never fire on arrival.

Two consequences carry over from the events. A trigger only sees an alert
whose event names an `entity_id` inside its target, so a first sighting that
is already terminal, which never had an entity, fires nothing. And a removal
announced from the registry alone after a restart carries `severity: unknown`,
so it fires `incident_ended` only at the `any` threshold; one with a restore
record (issue #350) carries the real severity and fires at its threshold.

**Events from a boot fire once Home Assistant has started** (issue #361). Core
arms automation triggers just before `homeassistant_started`, and at boot the
first fetch runs as a background task right after setup (#404), usually well
before that. So the coordinator holds what the
store fires until then and releases it in order, each event with the context it
would have had. A removal's entity stays registered until its event has fired,
since a device, area or label target only matches an entity it still tracks. An
alert that changed while HA was down is therefore announced a few seconds after
start rather than into a bus nobody was listening on. A reload, or an entry
added later, fires at once.

Downgrades are about one severity change in five on the dev box: fire tiers
stepping down, a cyclone bulletin easing, a flood advisory's final revision.

The sixth, `incident_started` (issue #326), reads no event. Four in ten ECCC
alerts and most NWS ones arrive before they are in effect, typically half a
day early, so Alert issued is the planner's moment and Alert starts is the
kiosk's. It keeps a timer
per targeted alert entity on its `onset` attribute, re-armed from the entity's
state on every write, and fires once per attribute value when the time (plus
the offset) arrives. It sees what the entity shows, so an alert whose onset
passed while Home Assistant was down does not fire on restart, and a source
that publishes no onset never fires it. No `expires` twin: on this box's
recorder ECCC moved `expires` on 47 of 55 in-place revisions and WMO on 153
of 156, so a "before it expires" trigger fired ahead of re-issues, not ends.

## Archival pattern (RFC §6.4)

Because registry-removed entities lose their friendly names in the
History dashboard, long-term retention of past alerts is a separate
concern from the live-data model. A reference blueprint ships at
[`blueprints/cap_alerts_archive_incident_removed.yaml`](../blueprints/cap_alerts_archive_incident_removed.yaml)
— listen for `incident_removed`, forward the payload to any notify
service.
