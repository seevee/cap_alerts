# Roadmap

Future work tracked for context — none of these are in scope until prioritized.

This file holds **design work that has no issue**: shape questions, deferred
refactors, and cleanups pinned to an external date. Anything with a concrete
reporter or a reproducible bug lives on the issue tracker instead, and anything
already shipped lives in [`architecture.md`](architecture.md).

---

## RFC submission waits on a soak beyond the custom-repository install base

**When:** after a stable release has soaked, as defined below, on an install
base wider than the custom-repository one. HACS default listing
([hacs/default#11005](https://github.com/hacs/default/pull/11005), merged
2026-11-04) is the means; the install base is the gate.

[`rfc.md`](../rfc.md) is the proposal and `cap_alerts` its reference
implementation. The RFC's status line used to gate submission on "enough field
testing", which named no condition. The custom-repository audience skews to
people who read the docs and run the companion card, so what it has not shown
is the ordinary configuration: a zone or GPS entry on weak hardware, several
entries, a language the maintainer does not read. Default listing is the
closest thing Home Assistant has to that population short of core itself, and
the Architecture Working Group weighs field evidence under that distribution,
not install counts.

The soak, so it can be judged failed or passed:

1. **Listed.** The integration is in the HACS default store, or an equivalent
   default distribution path.
2. **On a stable line that carries the lifecycle work.** The automation
   triggers (#280, #326) and the lifecycle-field restore across a restart
   (#350) are the two parts of the contract that no custom-repository user
   had for long, so the soak runs on the first stable release that ships
   both. That is 0.8.0 (2026-11-05), the day after the listing.
3. **Six weeks**, counted from the listing. Core releases monthly, so that
   spans at least one core update, and with it the restart and restore path
   on every install.
4. **No open bug on restore, triggers or privacy** at the end of it, and
   anything the wider base turned up written to
   [`evidence/`](evidence/README.md) as its own page. What no install
   observed in the window (a tsunami product, a GeoSphere cancellation, a
   power cut mid-storm) is listed there as unobserved, not counted as passed.

Not required: an install count, or a second Python integration consuming the
neutral layer. §5 of the RFC describes a hub extraction with three consumers
behind it as the path to stage 1. That is the path, not the gate: the hub
stays unscheduled until an outside consumer commits, and none has. Its in-repo
first step, the neutrality pass, is done (#216).

If the listing stalls for reasons unrelated to the integration, submission
goes ahead on the custom-repository evidence and says so. The gate exists to
make the evidence better, not to hand the decision to the HACS queue.

---

## Declared content identity (issue #116, not planned)

Closed without building. Each source's re-issue identity, and why it stays per
source, is in [`architecture.md`](architecture.md#re-issue-identity-is-per-source-issue-116).
The trigger to revisit is an out-of-tree provider under the hub split
(unscheduled; #216 was its in-repo first step) that needs identity declarable
rather than copied.

A user-facing identity strategy (`stable_event` vs. `message_strict`) was also
considered and isn't wanted: the choice belongs in the table per source, not in
a toggle the user has to reason about.

---

## Provider capability declarations — what the convention table left behind

The original `ProviderCapabilities` dataclass proposal is superseded:
`conventions.py::SourceConventions` is that mechanism, keyed by source rather
than by provider, and `classifies_marine` is literally a derived capability
flag (the options flow asks it instead of re-listing supporting providers).

The `provider == "…"` residue that used to sit beside it is gone (issue #216):
icons are a declared classifier per row, `language: auto` and the country
source resolve through row hooks, and the rows themselves live beside their
providers. What remains provider-shaped by design:

- `flows/<provider>.py` — per-provider option schemas. Genuinely
  provider-shaped UI, not table material.
- `diagnostics._endpoints` — the upstream URLs per provider. A declared
  `endpoints` hook would absorb it; worth doing when the hub extraction makes
  diagnostics a per-integration concern.

---

## Parameter extraction policy

Providers copy `<parameter>` blocks into `CAPAlert.parameters` wholesale (NWS,
ECCC, WMO and BBK also merge the event codes in), and nothing bounds what a
source can put there. It no longer threatens the recorder: `AlertEntity`
declares `parameters` unrecorded (#150), so the ceiling is measured without it
and the payload budget holds regardless of how much a feed sends.

What's left is a display and websocket concern — the block still rides on the
state object, so a source that publishes 40 KB of parameters ships it to every
connected frontend on every poll. Needs either a provider-declared allowlist of
keys to retain, or a size cap that drops low-priority parameters when exceeded.
The allowlist is the better fit for the convention table; the size cap is the one
that protects against a source we haven't sampled.

---

## Language as a setup-time choice

`CONF_LANGUAGE` is an options-flow setting, resolved to a concrete tag by the
coordinator and consumed by each provider when it selects an `<info>` block.

The original argument for promoting it to the config flow was that language
decides *which* alerts you see on bilingual providers. That's no longer true:
every provider now resolves language at info-block selection, ECCC yields one
info per declared language and merges the siblings, and #80 stopped MeteoAlarm
offering each region once per feed language.

The residue is narrower but real: the **region picker labels** during initial
setup come from `hass.config.language`, because the language option doesn't
exist yet at that point. `_picker_language()` already threads the configured
option through on reconfigure, so only first-run setup is affected. Someone
running HA in English who wants French region labels has to set up, change the
option, then reconfigure.

---

## Full multi-info CAP model

Phase B of the bilingual work. Current shape uses flat `headline` /
`description` / `instruction` with `_alt` sibling fields — sufficient for two
languages. The nested alternative:

```python
@dataclass(frozen=True, slots=True)
class CAPInfo:
    language: str
    headline: str = ""
    description: str = ""
    instruction: str | None = None
    # ... other per-info fields

class CAPAlert:
    # ... identity, classification, timestamps, geography ...
    infos: tuple[CAPInfo, ...] = ()
    # flat fields stay as a "resolved" view for the preferred language
    headline: str = ""  # resolved from infos by coordinator
```

Nothing shipped has forced this, and two candidates that looked like they would
have both been solved without it:

- **WMO.** SWIC bodies are frequently multilingual (46 of the 110 sources
  sampled 2026-08-03), but two languages fit the flat `_alt`-sibling shape, and
  the provider selects one `<info>` plus one alternate (#59).
- **ECCC (#45).** One `<info>` per area group, which is the shape that should
  force nesting — but `_select_region_infos` picks the *region-matching* block
  per language and merges those siblings, so one document still yields one
  alert.

What would actually force it is a document where the user's location matches
several area groups at once and all of them need presenting, or where blocks
differ in more than language. Breaking internal change; best done alongside the
provider that needs it. The card adapter and attribute shape shouldn't need to
change if resolved flat fields are kept.

---

## NAAD 48-hour repository as a cold-start source

ECCC streaming shipped in 0.2.0 and its design lives in
[`architecture.md`](architecture.md) → *ECCC — NAAD streaming*. The NAADS
**48-hour HTTP short-term repository** is now in use for the gap it can close
(#164): every heartbeat lists the last ten alerts as `(sender, identifier,
sent)` triples, the repository serves each by a URL built from that triple,
and the ingest (`NAADIngest`) fetches whatever it has not seen. That covers a
reconnect window without depending on the GeoRSS index, which omitted live
alerts in every sample taken from 2026-07-30 until the gap closed on 2026-10-02.

What stays open is **cold start**. Setup and the periodic resync still go
through the GeoRSS feed, so the `_download_feed` truncation guard and the
partial-feed tolerance below still matter, and an alert the alertready index
omitted before setup is only recovered if it is still in the heartbeat's
last-ten window. The repository cannot enumerate (directory paths 404, the
filename encodes a `sent` you only learn from an index), and the one source
that can — `alertsarchive.pelmorex.com`, a `POST datepicker=` HTML listing —
sits on the domain the NAAD decoupling exists to move off, with no successor
staged. Persisting the live doc set across restarts is the fallback design if
the archive goes with the sunset; it has to bound what it writes, since the
only thing persisted today is each live alert's lifecycle fields (#350) and
`GeometryStore` is kept unpersisted over SD-card write amplification.

---

## Remove the pelmorex NAAD host (cleanup)

**When:** after the legacy `rss.naad-adna.pelmorex.com` host retires. Pelmorex
announced ~late Sept 2026; the host still served on 2026-11-16. Not before:
both hosts stay in `auto` until then (#427).

The GeoRSS host union (#38) fetches both NAAD hosts and unions their entries
because alertready persistently dropped live alerts pelmorex carried, while
pelmorex retains a shorter window. Sampling from 2026-07-30 found a gap in
every sample until 2026-10-02, when it closed (five one-sample blips in the
2,447 samples to 2026-10-27), so the union now guards against a regression
rather than covering a known gap. The regression has happened once: on
2026-11-06 alertready answered 200 for five hours (13:07Z to 18:07Z) without
taking a new alert, and 27 Actual/Public alerts, three of them Severe, were
on pelmorex alone until it caught up. A polling entry on alertready alone
would have been up to five hours late on those.

Until then the sunset repairs (#163, `issues.py`) cover the two configurations
that depend on the host: streaming off, and `feed_source: pelmorex`. Each gets
a repair card with a confirm flow that writes the recommended option.

Once pelmorex is gone it will simply fail every poll, which the union tolerates.
Removing it means: drop `NAAD_FEED_PELMOREX` and the `pelmorex` value from
`NAAD_FEED_HOSTS` / `NAAD_FEED_UNION_ORDER` in `providers/eccc.py`, drop
`pelmorex` from the `CONF_FEED_SOURCE` selector in `flows/eccc.py` (leaving
`auto` = alertready-only), and update the `feed_source` strings. Before
removing anything, re-run the sampler summary (`scripts/naad_feed_diff.py
--summary`) over the weeks up to the retirement: if alertready's gap has
reopened or it has stalled again, escalate first, since nothing will be
covering for it afterwards. Dropping the
`pelmorex` value retires `ISSUE_ECCC_FEED_SOURCE_PELMOREX` with it (the
streaming-off repair stays, since the thin index is the reason it exists).

---

## Partial-feed tolerance (authoritative vs. best-effort diffing)

The ECCC feed guard (`eccc.py::_download_feed`) is all-or-nothing: a body that
doesn't arrive complete (non-empty, ending in `</feed>`) is discarded and the
poll fails. This is deliberately **fail-closed**: `AlertStore.process` keeps a
tracked alert *absent* from a poll only until its published expiry, and ends
one with no expiry on absence (*Absence handling* in `architecture.md`) — so
salvaging a truncated feed would mark live alerts stale and fire false
`incident_removed` events for the expiry-less ones, i.e. a false "all-clear,"
the worst failure mode for a weather-alert system. Discarding
instead keeps the last-known-good snapshot (the coordinator retains `data` on
`UpdateFailed`; `_sync_alert_entities` computes an empty removal set, so no
alert entities are deleted) at the cost of the poll going stale.

BBK is the one provider that carries on with part of its feed. In GPS and
tracker scopes it reads five channel indexes, and a MoWaS warning, which
publishes no `expires`, used to end on a failed index and be created again
when the index answered (#453). The last good read of a failed index now
stands in for it for 90 minutes, which is local to the provider and bounded;
past the bound the warnings end as before. The design below would close it
for every source.

The limitation this leaves: a partial feed still contains valid, parseable
entries, and on a **cold start / backfill** there is no prior snapshot to fall
back to — a persistent truncation yields an empty integration (a failed first
fetch: retried in the background at boot since #404, `ConfigEntryNotReady` on
a running instance), genuinely withholding alerts that *did* arrive.

**Proposed** — make the diff **state-aware** rather than always-authoritative,
by threading a "feed completeness" signal from the provider into the store:

1. Complete feed → authoritative: process adds *and* removals (current
   behavior).
2. Partial feed, steady state → **suppress removals** (absence is "unknown," not
   "ended"); optionally still surface the adds/updates that arrived. An alert
   that genuinely ended lingers until the next complete feed — the safe
   direction.
3. Partial feed, cold start → **salvage** the arrived entries (nothing is
   tracked yet, so there is zero false-clear risk) instead of coming up empty.

Requires: `Provider.async_fetch` (or a richer return type) to report
completeness; `AlertStore.process` to take an `authoritative: bool` gating the
removal branch; the coordinator to pass it through. Streaming ingestion must
apply the same rule — its initial/gap backfill is exactly case 2/3, and it must
fail-closed on an incomplete *steady-state* backfill for the same reason.

**Open decision — entity availability on a failed/partial poll.** Today a failed
poll marks every entity `unavailable` (the #16 contract, pinned by
`test_mobile_lifecycle.py`). That is correct for *location-resolution* failures
(offline tracker / unresolvable country: we don't know where the user is, so we
can't assert their alerts). A pure *transport* failure at a fixed location is
different: the last-known alert set is still valid, so staying available with
stale data — staleness surfaced by the count sensor's `last_reported` — is
arguably safer
than graying out an active warning. Reconciling the two needs
**failure-type-aware** availability, not a blanket override, which would reverse
#16 for the mobile case.

## Conditional GET on single-document feeds

The Australian state feeds (#127) are one document per poll, 19 KB to 556 KB,
fetched whole every cycle. NSW, QLD and TAS answer with an `ETag` and
`Last-Modified` (WA rejects `HEAD` and was not checked); NSW regenerates every
minute or two, so a 304 would only save the transfer on the quieter feeds, but
QLD and TAS sit still for long stretches. The shared helper now exists:
`providers/revalidate.py` (`FeedValidators` + `fetch_feed_text`, issue #304)
revalidates WMO's index feeds and the TWC product slots and replays the body
on 304. AU would be its third caller; ECCC still carries its own copy inside
its retry loop (shared by its entries since #420), and
could move over once the truncation guard is folded in. Not urgent: aiohttp
negotiates gzip, which takes NSW to 65 KB on the wire.
