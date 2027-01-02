# Architecture

Design-level reference for `cap_alerts`. The README covers the entity model and user-facing behavior, and `AGENTS.md` the file layout and per-poll data flow; this document captures the rationale behind choices that aren't self-evident from the code, plus field-mapping tables.

For in-progress items and ideas not yet landed, see [`roadmap.md`](roadmap.md).

---

## Alert Identity

The `id` field on `CAPAlert` must remain **stable across the lifecycle of a single weather event** — not just a single API message. When NWS issues an Update or Cancel for an existing warning, the new message gets a new URI (`@id`). Hashing the URI would make the entity vanish and a new one spawn, breaking Home Assistant state history.

### Strategy: lifecycle-aware hashing

**NWS (VTEC-bearing alerts)** — Hash the VTEC event identity tuple: `office.phenomena.significance.tracking`. A VTEC like `/O.NEW.KILN.SV.W.0001.250412T1430Z-250412T1530Z/` encodes these components plus an action code and time window. The action code (`NEW`, `CON`, `CAN`, `EXP`) changes across the event lifecycle, and the time window changes on extensions (`EXT`). Both must be excluded from the hash; tracking number alone disambiguates concurrent events of the same type from the same office.

The year is excluded too. VTEC carries it only in the begin time, and NWS rewrites that to `000000T0000Z` once the event is in progress: KMTR.SC.Y.0144 went from `261129T1200Z` on its NEW to zeros on its CON (live feed, 2026-11-30). A key with the year changed the id at the first product after onset, and a cancellation that was that first product matched no tracked id. Tracking numbers reset each January, so dropping the year collides only if the same office, phenomenon, significance and number are live across the reset.

```
VTEC: /O.NEW.KILN.SV.W.0001.250412T1430Z-250412T1530Z/
  → stable identity: KILN.SV.W.0001
  → id = sha256("KILN.SV.W.0001")[:12]
```

**NWS (non-VTEC alerts)** — Some alerts (Air Quality Alerts, Special Weather Statements, certain advisories) lack VTEC. `_compute_alert_id` still falls back to `sha256(url)[:12]`, but that message-level identity is *not* sufficient on its own: these products carry no supersession protocol at all, so NWS re-transmits them as a fresh `messageType: Alert` with a new `urn:oid:` identifier and an empty `<references>`, leaving the message they replace active until its own `expires`. One running advisory therefore spawns an entity per transmission. Measured on the national feed 2026-08-06: 23 of 65 active non-VTEC alerts were surplus re-issues (35%), the deepest cluster six messages of one Air Quality Alert, with `<references>` populated on none of the 65.

`nws_conventions.collapse_nws_reissues` — a `merge` stage on the `"nws"` table entry, run by the provider once pagination completes — collapses each group to its newest transmission and re-mints the id from a content key: `sha256("{sender}|{AWIPSidentifier}|{event}|{UGC set}")[:12]` via the shared `episode_id`. `AWIPSidentifier` names the product *and* the issuing office (`AQABOU` = Air Quality Alert out of Boulder), which is the slot a re-transmission supersedes; the UGC set keeps genuinely concurrent advisories apart. No window enters the key, which is what retires a finished-but-unexpired advisory — NWS stamps these with an `expires` well past the window they describe. VTEC-bearing alerts and degenerate keys (no product, no areas) are passed through untouched, so the collapse never fires on an unknown.

NWS also serves each segment of one product as its own feature, and every segment carries the same VTEC event tuple, hence the same id. `nws_conventions.merge_nws_segments`, a `merge` stage that runs before the re-issue collapse, folds them into one alert (issue #463). **One segment supplies the content whole**: headline, description, instruction, `ends` and VTEC. It is the nearest segment to the entry's position, and the last to end among those equally near. Where the service did the matching (`zone=`, `point=`), every segment returned applies, so the last to end is the whole rule. Where the provider places the alerts itself, it hands the stage each message's distance through `StageContext.distances_km`, a message it could not measure ranks after every one it could, and each `segments` entry states its own `distance_km`. Segments differ in substance, so another zone's text is the wrong text however long it runs. No text is joined, by the same rule as the MeteoAlarm day merge, and what each segment said goes to the `segments` attribute, one entry per message in zone order (`identifier`, `area_desc`, `geocodes`, `onset`, `expires`, `ends`, `headline`, `description`, `instruction`, `distance_km`). The area is the union of the segments' zones, geocodes and shapes, and the window widens to the earliest `onset` and the latest `expires`, so the alert is live while any covered zone is. Two kinds of message share the id without being segments, and both are left out first: one that cancels or upgrades the event for its own zones (VTEC `CAN` or `UPG`), which NWS keeps listed for hours while the other segments run on, and an earlier product's message whose zones a later product covers in full, a later message that cancels or upgrades a zone counting as covering it. An event left with nothing but cancelling or upgrading messages keeps them, so it ends. On the national feed on 2026-12-16 that was 4 of 65 shared ids, and before the rule the cancelled zones joined the live alert's area. `segments` is declared unrecorded, since it repeats text and grows with the segment count. On the national feed on 2026-12-03, 38 of 383 VTEC ids were shared by 116 features; before the stage, the store kept the last one in the list and dropped the rest. A per-segment id was measured and rejected: over 24 h, the zone grouping changed at least once in 26 of 39 multi-segment events with two or more products.

**ECCC** — Stable key is `sha256(sender + sent + primary_CAP-CP_eventCode + polygon_hash)[:12]`. Fields are language-independent: `<sender>` is the issuing office, `<sent>` is the second-precision issue timestamp, the CAP-CP `<eventCode>` value (e.g. `freezing-drizzle`) is a language-independent profile code, and `<area>/<polygon>` is geometric. Urgency is deliberately excluded — urgency shifts between revisions (`Likely` → `Observed`) and would produce different IDs on each update. Two language siblings of the same revision share identical values for all four inputs and therefore hash to the same ID, enabling bilingual merge. Revision chains (NEW → UPDATE → CANCEL) are resolved to the leaf via CAP `<references>` before the key is computed, so only the current revision's key is active.

### Why not just hash the URL?

Message-level identity, not event-level. NWS alerts go through `NEW → CON → CAN` with a different URI at each stage — hashing the URL would churn entities through every phase change. VTEC exists precisely to express event identity across messages.

### Scope of the problem

The `/alerts/active` endpoint only returns current alerts. The failure mode is: entity `_abc123` disappears and entity `_def456` appears, and HA sees them as unrelated. State history for the warning splits across two entity IDs. Lifecycle-aware hashing prevents this.

### Re-issue identity is per source (issue #116)

Sources break identity in three different ways, and each needs a different fix:

- **Episode chains.** One continuous warning published as a chain of messages over adjacent windows (MeteoFrance per day, FMI per window edge). Collapsing them needs a per-sender run rule, which is what `EpisodeDialect` is.
- **Re-issue duplication.** The same warning re-transmitted under a fresh identifier while the superseded message stays live until its own `expires`. Nothing to merge, duplicates to discard. NWS non-VTEC (#115) and half of MeteoFrance (#37).
- **Re-issue churn.** A fresh identifier per message, but the superseded message stops existing because the feed is regenerated whole. Nothing duplicates, yet a per-message key renames the entity every re-issue and costs its history. Every Australian state feed. The fix is reading a stable substring out of the message, not a shared mechanism.

Reaching for `EpisodeDialect` on a re-issue case means inventing a run rule for messages that don't form a run.

A source is safe with either a stable identifier or a supersession protocol we honor:

| Source | Key | Safe because | Settled in |
| :-- | :-- | :-- | :-- |
| NWS, VTEC | VTEC event tuple (`_compute_alert_id`) | VTEC is a supersession protocol | #115 |
| NWS, non-VTEC | content key (`collapse_nws_reissues`) | the stage discards the superseded transmissions | #115 |
| ECCC | `sha256(sender + sent + eventCode + polygon_hash)` | `<references>` resolved to the leaf before the key is minted; would churn otherwise | |
| WMO | `sha256(identifier)` (`_compute_wmo_id`) | identifiers stable across `Update`/`Cancel` | |
| MeteoAlarm, most senders | `sha256(identifier)` | identifier collisions are distinct concurrent warnings | |
| MeteoFrance | content key (`meteofrance_identity`) | nothing on the wire | #37 |
| GDACS | `sha256(eventtype + eventid)` (`_compute_gdacs_id`) | the published id churns per episode but carries a stable event id | #124 |
| BBK / NINA | `sha256(identifier)`, one per revision (`compute_bbk_id`) | every revision names its predecessor in `<references>` | #212 |
| AU: NSW, TAS | `sha256(state + incidents + eventCode)` (`compute_au_id`) | `<incidents>` is stable per fire while `identifier` re-mints per update; TAS publishes more than one product per incident, hence the event code | #213, #221 |
| AU: QLD warnings | `sha256(state + areaDesc + eventCode)` (`compute_au_id`) | `WARN-n` re-mints on most updates and names no predecessor (36 re-mints across 74 ids in 46 h, 2026-09-20 to 09-22); concurrent warnings on one fire differ by street set, so the area is the key | #233 |
| AU: QLD incidents, WA | `sha256(state + identifier)` | `QF7-…` numbers and DFES ObjectIds hold across updates | #233 |
| GeoSphere Austria | `warnid` | stable per warning | #300 |
| U.S. Tsunami Warning Centers | product + incident | identifiers are reused across products, so the product qualifies them | #298 |

**`<references>` is honored and is not a substitute.** Within a poll `cap.resolve_chain_leaves` drops every revision another document in the batch references, and ECCC, WMO and BBK run it before minting. Across polls the store matches incoming references against the previous poll's identifiers. But the sources that break identity are the ones that don't populate it: measured 2026-08-06, `<references>` was on 0 of 65 active non-VTEC NWS alerts, and none of the four Australian feeds publish it.

**Why there is no declared identity mechanism.** Three content keys exist today (MeteoFrance, NWS non-VTEC, QLD), and each is a composition over the provider-neutral `episode_id()` or a few lines beside the provider's own key. A declared extractor on `SourceConventions` was the obvious generalization and was not built, for three reasons that still hold:

- **Stages are the mechanism, `identity` is per-alert only.** A per-alert hook can't discard: collapsing N messages onto one id leaves the id-keyed store picking the survivor by list order, and NWS returns newest first. Re-minting and discarding happen together or the mechanism is a stage.
- **Wiring the hook everywhere moves entity ids.** NWS, ECCC and WMO don't consume `identity`, and adding it renames entities in live dashboards for no gain.
- **A content key is unsafe alone.** `episode_id` excludes severity so an escalation updates in place, which is what created the MeteoFrance green-marker collision `keep` patches. Per-source key, never one key applied blind.

The case that would reopen this is an out-of-tree provider under the hub split (#216) that needs identity declarable rather than copied from a sibling provider.

---

## Entity Identity & Registry Discipline

Implements RFC §2.2 (stable entity_id derivation) and §2.5 (registry cleanup).

### entity_id shape

The integration suggests

```
cap_alert_<slug(event)>_<8-hex>
```

where `<8-hex>` is `sha1(unique_id)[:8]`. The hash disambiguates alerts that share an event name (e.g. two concurrent "Severe Thunderstorm Warning" entries from different offices) without relying on Home Assistant's `_2`/`_3` numeric-suffix fallback, which can outlive its source and break history when the originally-suffixed entity is removed.

What actually lands in the registry carries the device name in front:

```
sensor.cap_alerts_nws_cap_alert_tornado_warning_1f0c6a62
```

This is Home Assistant's doing, and the naming makes it easy to miss. `AlertEntity.suggested_object_id` does *not* become the registry's `suggested_object_id`: `entity_platform._async_derive_object_ids` routes an integration-provided value into `object_id_base` instead, and the registry's own contract is that "`suggested_object_id` will not be prefixed with the device name; `object_id_base` will be prefixed with the device name if `has_entity_name` is True". These entities set `has_entity_name`, so the prefix is applied — measured on a live instance, 70 of 70 alert entities carry it, none match the unprefixed shape this document described until 2026-08-12.

The prefix therefore follows the *device*, which users can rename: a device renamed to "CAP Alerts METEOALARM Cher" yields `sensor.cap_alerts_meteoalarm_cher_cap_alert_…`. Dropping `has_entity_name` would restore the unprefixed form and rename every alert entity in every existing install, which is not worth it — the entity_id was never the identity anyway (see below), and `docs/frontend_hints.md` already tells cards not to parse it.

`unique_id` is unchanged (`{entry_id}_{provider}_{alert_id}`), so the recorder links survive any entity_id rename.

### Batched sync

Each coordinator callback computes full `to_add` / `to_remove` sets from `set(coordinator.data)` vs. the tracked dict and then issues a single `async_add_entities(...)` followed by idempotent `async_remove` calls (gated on `ent_reg.async_get(entity_id)` so double-removal is a no-op). This avoids the per-entity churn RFC §2.5 flags as the anti-pattern.

### Restart grace

Registry entries hydrated at startup stay until the store settles them. Each sync passes `coordinator.boot_pending_ids`, the ids known before the restart that no fetch has settled yet, to `_classify_sync`, which exempts them from removal. Settling takes a second fetch, not a second update: a stream rebuild a minute after boot can't recover what the seed backfill missed (#252). Before any fetch has landed the sync returns without removing anything, since at boot the platform loads before the first one (#404). This tolerates the RFC §2.5 scenario where HA restarts in the window between an upstream cancellation and the coordinator observing it, at a cost of up to one extra `scan_interval` of lingering entities in genuinely-cleared cases.

### First fetch at boot (issue #404)

Core leaves `starting` only once every entry's setup returns, so a first fetch
inside setup held the startup banner for the slowest source (WMO China took
49.6 s on the dev box). At boot, setup now restores, loads the platforms and
returns; the fetch runs as an entry background task. Added or reloaded on a
running instance, the first fetch still blocks, so a bad scope fails as
`ConfigEntryNotReady` where the user sees it.

Until that fetch lands, `coordinator.data` is `None`, and four things follow
from it. The sensors read unavailable rather than `unknown` or a count of 0, so
a boot still goes unavailable → real state with no stop between. The entity
sync does nothing, since no data says nothing about which alerts are gone. A
failed fetch retries on core's failed-setup backoff (5 s doubling to 80 s,
capped at the poll interval) through `UpdateFailed(retry_after=...)`, instead
of waiting a full interval. The ECCC stream starts on the first fetch that
lands, because that fetch seeds the active set. Events it fires before
`homeassistant_started` are still held for the armed automations (#361).

An entry whose scope reads a tracker or a country entity holds that fetch
until both resolve. They restore a moment after the entry does, and fetching
before then would log an error for what is only boot ordering. The wait ends
when core has started: every integration has set up by then, so an entity that
still does not resolve fails the fetch the usual way.

---

## The two halves (issue #216)

The package is two halves with one seam between them, and the seam is what
would move into a hub, then into core (`rfc.md` §5).

**The neutral half** knows no provider by name: `model.py`, `normalize.py`,
the mechanism in `conventions.py`, `icons.py`, `store.py`, `payload.py`,
`geometry_store.py`, `sensor.py`, `views.py`, `websocket.py`, and
`coordinator.py`. `tests/test_neutral_layer.py` pins it: no provider id as a
string literal, no provider-prefixed identifier, no import from a provider
module. Prose is free to say where a number was measured, and `CAPAlert` keeps
the field names it publishes.

**The provider half** is everything under `providers/`, the flows, `const.py`
and `diagnostics.py`. A shipped source is one fetch module plus one
convention module, `providers/<name>_conventions.py`, which holds its
`SourceConventions` row, the helpers that row references and its icon
classifier, and exposes them as a `CONVENTIONS` mapping the provider returns
from `AlertProvider.conventions`. The coordinator puts those rows into force
(`conventions.register_source`) when it builds the provider, so the neutral
modules can resolve a row from the strings an alert carries; the options flow
reads them straight off the provider instead, so it is right for an entry that
has not loaded. `tests/conftest.py` registers every shipped provider's rows the
same way. Nothing in the neutral half is edited to add a provider.

Three seams carry the rest. Providers raise `ProviderError` (`providers/`) and
the coordinator turns it into Home Assistant's `UpdateFailed` once, in
`_async_fetch_data`. The store takes an event sink and a registry lookup as
callables, not a `hass`. A provider that ingests in real time implements
`StreamingProvider` and hands the coordinator a `PushIngest`; the coordinator
gives it the shared pipeline through `IngestHost` and never sees the transport
(see *ECCC — NAAD streaming*).

---

## Shared Normalization (`normalize.py`)

Providers map API fields to `CAPAlert` as directly as possible — they do not normalize. All cross-provider normalization lives in `normalize.py`, called by the coordinator after fetching. Single source of truth for how raw provider values map to the integration's semantic fields.

### Severity

CAP canonical values: `extreme`, `severe`, `moderate`, `minor`, `unknown`. Dispatched through the source's convention row (`SourceConventions.severity`), because the right signal differs:

- **NWS** — CAP `<severity>` is unreliable. VTEC significance is authoritative: `W` (Warning) → severe, `A` (Watch) → moderate, `Y` (Advisory) → minor, `S` (Statement) → unknown. Specific phenomena override the significance-tier default (e.g. Tornado Warning, Extreme Wind Warning → extreme).
- **ECCC and other CAP-native providers** — CAP `<severity>` is trustworthy; lowercase it. Values outside the canonical set clamp to `unknown`.
- **MeteoAlarm** — when the `awareness_level` parameter (`"N; color; Label"`) is present, the color token drives the canonical severity (`yellow` → moderate, `orange` → severe, `red` → extreme, `green` → unknown). EUMETNET members publish color consistently while CAP `<severity>` is sometimes blank or off-axis, so color is the authoritative signal. Falls back to lower-cased CAP `<severity>` when the parameter is missing or malformed.
- **A new source** with its own signal (a level code, a title tier) declares a `severity` hook on its row in `providers/<name>_conventions.py`; `normalize.py` is not edited.

### Lifecycle filtering is centralized

Providers used to filter `msgType=Cancel` themselves. That's a semantic decision, not a fetch decision — it belongs in the normalization layer. The pipeline is:

```
fetch → normalize (sets phase) → store.process (drops Cancel/expired, then diffs)
```

Different providers express cancellation differently (NWS: VTEC `CAN` + `msgType=Cancel`; WMO: `msgType=Cancel` plus revision-chain resolution via CAP `<references>`; MeteoAlarm: status/absence from the country feed). ECCC is the exception that proves the rule: it does **not** signal termination through `msgType` at all — an ended alert keeps `msgType=Update` and marks the area group `ended`/`cancelled`/`transitioned_out` in the `Alert_Location_Status` CAP parameter (see *ECCC — NAAD Atom mapping → Lifecycle*). The provider reads that into `CAPAlert.lifecycle_status`, which `_compute_phase` maps to `cancel` when `expires` is still in the future and `expired` once it has passed (issue #95) — an announced early end must not be reported as a run to completion, which is the same distinction `store._infer_terminal_phase` already draws for an alert that vanishes silently. Normalization maps all of these to a terminal `phase`, and filtering happens once — not N times in each provider.

### State truncation

The `event` field becomes the entity's `native_value` (state), which HA caps at 255 characters. `normalize.py` truncates with an ellipsis. Relevant for international CAP providers that sometimes put full descriptions in `<event>`.

---

## Provider Layer (`providers/`)

The `AlertProvider` protocol isolates API-specific logic behind a uniform interface:

```python
class AlertProvider(Protocol):
    @property
    def name(self) -> str: ...
    @property
    def conventions(self) -> Mapping[str, SourceConventions]: ...
    async def async_fetch(
        self,
        session: aiohttp.ClientSession,
        config: Mapping[str, Any],
        options: Mapping[str, Any],
        *,
        cap_content_cache: CAPContentCache | None = None,
        user_agent: str | None = None,
    ) -> list[CAPAlert]: ...
    async def async_validate_config(
        self,
        session: aiohttp.ClientSession,
        config: Mapping[str, Any],
        *,
        user_agent: str | None = None,
    ) -> str | None: ...
```

### Coordinator-side resolution

Providers are decoupled from HA internals. The coordinator resolves these **before** calling the provider:

- **Tracker mode** → resolves `device_tracker` entity to lat/lon; provider sees `CONF_GPS_LOC` only.
- **Country-source mode** → resolves a country entity's value to the source's country code through the row's `country_code` hook (MeteoAlarm's reads codes, ISO aliases and geocoder names).
- **Language `"auto"`** → through the row's `resolve_language` hook: ECCC resolves to `en-CA` or `fr-CA`, MeteoAlarm to the two-letter prefix, WMO and BBK pass `hass.config.language` through verbatim. NWS, GDACS, AU and TWC declare no hook, take no language, and leave `auto` in place. GeoSphere declares no hook either and offers no `auto`: its option is `de` or `en`, defaulting to `de`.

Keeps providers testable without a running HA instance, and keeps the coordinator free of any provider's name: what a resolution means is declared on the row in `providers/<name>_conventions.py`.

### Why a separate layer

1. **Batching varies.** NWS takes multi-zone queries (`?zone=OHC049,OHC035`). ECCC returns a national feed with no server-side filtering. BoM, DWD, MeteoAlarm each differ.
2. **Parsing varies wildly.** GeoJSON features (NWS), Atom XML with CAP extensions (ECCC), CAP-over-JSON (MeteoAlarm, BBK), RSS indexes of CAP XML (WMO), RSS items with no CAP body (GDACS), EDXL-DE envelopes of CAP XML (AU), projected GeoJSON with no CAP at all (GeoSphere), undocumented per-product JSON slots pointing at CAP XML (TWC). One coordinator method can't sanely handle all of them.
3. **Testing.** Providers run against recorded API responses without a coordinator or HA.

### Shared CAP parsing (`cap.py`)

ECCC and WMO both carry standard CAP 1.2 documents inside different envelopes (Atom vs RSS), so the CAP body parser is factored into `providers/cap.py` — a provider-neutral module exposing the `CAPDoc` / `CAPInfoDoc` containers, `parse_cap_alert` (namespace-agnostic), and `resolve_chain_leaves`. It depends on nothing else in the package — providers import the parser, never each other — so a third CAP-based provider reuses it without touching ECCC. Envelope-specific concerns (Atom pre-filtering and bilingual merge in `eccc.py`, RSS link extraction and expiry pre-filter in `wmo.py`, event-name recovery) stay in their respective provider modules.

### Message status (issue #438)

CAP's `<status>` says whether a message is real. `Test` is to be disregarded by
every recipient and `Exercise` is for designated participants only, so neither
reaches a default entry. Every provider applies one rule, `cap.admits_status`,
at ingest: `Actual` and an empty status pass (a missing one is a malformed
document, and dropping a real alert over it is the worse error), `Test` and
`Exercise` pass only when the entry sets `include_test_messages`, and `Draft`
and `System` never do. The option is read through
`providers.wants_test_messages`.

Where the rule runs is the point. It sits ahead of every step that reads
`<references>`: a provider's own chain resolution (`resolve_chain_leaves` in
ECCC, WMO and BBK), NWS's re-issue merge and cancellation lookup, ECCC's stream
admission, and the store's claim and supersession matching. A drill that names
a live warning as its predecessor would otherwise end or replace it. With the
option on, a drill is admitted and the chain rule applies to it as written.

`status` stays on the record and the entity, so a consumer can still tell a
drill apart when the option is on. GDACS and GeoSphere build every record as
`Actual`, so the options form withholds the toggle there. The AU provider
skips the rule for Tasmania, see *Australia*.

### Area geocodes

`CAPAlert.geocodes` is the **complete** area-geocode surface for every provider: a
`{scheme: (codes…)}` container carrying the CAP `valueName` (or the GeoJSON geocode key for
NWS) as the feed publishes it — `UGC`, `SAME`, `EMMA_ID`, `NUTS3`, whatever a source invents
next. An unrecognized scheme passes through untouched: a per-source normalization table
would need editing per source and can mislabel a scheme (an `EMMA_ID` once shipped as
`geocode_same` — issue #24), whereas the published key cannot lie about its origin.

The one exception is a scheme whose `valueName` **embeds its own version**, which ECCC's
two do. Those publish under a canonical short name instead: `layer:EC-MSC-SMC:<version>:CLC`
becomes `CLC`, `profile:CAP-CP:Location:<version>` becomes `SGC`. Rewriting is by anchored
pattern (`model._CANONICAL_SCHEMES`), not by an enumerated list of known versions, so a
source bumping its version costs no edit anywhere — ECCC has already done exactly that to
its layer names (`:1.0:Alert_Name` → `:1.1:Alert_Name`). Two raw schemes that canonicalize
together are unioned rather than one winning, so a feed publishing both versions mid-bump
keeps every code exactly once.

This matters because the container is the published attribute (below). Before the aliases
came off the wire a consumer read `geocode_clc` and never saw a version; leaving the raw
key in the container would have handed that maintenance to every card and template instead.

Providers build the container with `model.geocodes_from()` — the one funnel, which
de-duplicates values per scheme order-preserving (a value repeated across `<area>` blocks
is one code), drops empty schemes and values, and returns an immutable mapping.
`providers/cap.py` de-duplicates at parse time too, so `CAPInfoDoc.geocodes` is already
clean for its non-model consumers (ECCC province matching, marine detection). Serialization
is sparse: `geocodes` is omitted entirely when empty.

The container is the **one read path**, in code and on the wire. Integration code that
reaches for a well-known scheme uses the `GEOCODE_*` names `model.py` exports (`CLC` and
`SGC` for ECCC marine detection and province matching); the `geocode_*` accessors that
used to wrap those lookups had no reader left in the integration and came off with the
rest of the one-provider fields (issue #292). They were never attributes either:
`to_attributes()` publishes the container alone, because an alias is the same codes a
second time, and on the live ECCC alert that overflowed the recorder it was 5,510 bytes
of a 19,080-byte payload — the geocode surface stored twice over (issue #150). Consumers
read `geocodes` and get every scheme; the card's `collectZones` already flattens it.

**A new scheme needs no model change** — it lands in `geocodes` for free, and version
bumps are absorbed by canonicalization on the way into the container, so no provider
needs an edit when a source moves `…:1.0:CLC` to `…:1.1:CLC`.

`is_marine` is **not** read back off the container — each provider computes it locally
before constructing the alert (NWS from UGC + zone codes, ECCC from the CLC prefix), so
the marine filter does not depend on promotion.

### Geocode-prefix filter (issue #73)

An opt-in, **provider-neutral** narrowing keyed on the container above:
`geocode_prefixes` (options flow, `list[str]`, absent by default) keeps only alerts
carrying an area code that starts with one of the configured prefixes. It runs in
`coordinator.async_apply` beside the marine filter — normalize → marine → geocode → geometry →
store — so it applies to every provider and to every ingestion path (poll, stream, backfill)
identically. It is a *layer*, not a mode: it narrows whatever the entry's location filter
already returned rather than replacing it.

Motivating case: WMO SWIC sources that publish no per-alert geometry have exactly one
usable location mode, country-wide. `cn-cma-xx` (China, CMA) is the confirmed one — 0 of 60
sampled bodies carried a `<polygon>`, so GPS mode tripped the fail-loud guard on every poll
and the entry never initialized, while country-wide yielded 234 active alerts for a single
entry (enough to destabilize the frontend: *"Client unable to keep up with pending messages"*).
The same source carries the `zh-CN` `<info>` blocks issues #59/#72 exist to select, so
Chinese-language users were forced into that mode. Measured 2026-08-04, prefixes reduce the
234 to 1 (`11`, Beijing), 4 (`31`, Shanghai), 9 (`44`, Guangdong), 21 (`37`, Shandong),
28 (`13`, Hebei).

Design points:

- **Prefix, not exact match.** Area codes are hierarchical, so a prefix is a scope:
  `13` = Hebei, `1307` = Zhangjiakou, `130709000000` = Chongli. Exact matching would make
  a user enumerate every county code — 28 of them for Hebei alone.
- **Scheme-agnostic.** There is no cross-provider scheme-priority registry to resolve
  "the" code from (MeteoAlarm's is country-scoped; WMO sources publish arbitrary schemes —
  CMA's `CPEAS Geographic Code` appears in no existing table), so every value under every
  `valueName` is compared. A colliding prefix over-matches — keeping extra alerts — rather
  than dropping wanted ones.
- **Variable code lengths.** Of 488 sampled CMA codes, 481 were 12 characters and 7 were 6
  (Chongqing districts). Matching is a plain `startswith` with no zero-padding in either
  direction; the consequence — a pasted full-length code will not match a shorter sibling —
  is documented in the field description rather than worked around, and locked by a test.
- **Fail-loud only on a capability failure.** `UpdateFailed` when the feed returned alerts
  but *none* carry any geocode, the exact parallel of "this source publishes no per-alert
  geometry" in the GPS filters. Zero *matches* is not a failure: "no alerts in my area" is
  the normal steady state, and failing there would leave the entry unavailable most of the
  time, inverting what unavailability means. A typo'd prefix instead surfaces as a one-shot
  `WARNING` (naming codes the feed actually publishes, re-armed on the first match), the
  same pattern as `_tracker_resolve_warned`.
- **Free-text, not a picker.** Building a picker would need a full CAP-body sweep (~500
  fetches for CMA) to enumerate areas, since the RSS envelope carries no geocode.
  Unacceptable latency inside a config flow. Worth revisiting if SWIC ever exposes an area
  index.

### Error contract

- `ProviderError` (`providers/__init__.py`) for transient errors (network, 5xx, parse issues). The coordinator translates it to `UpdateFailed` in one place, message untouched; HA handles retry. No provider imports `UpdateFailed` (pinned by `tests/test_neutral_layer.py`).
- Permanent misconfiguration (invalid zone, unknown province) is refused in the config flow by the provider's `async_validate_config`. Nothing raises `ConfigEntryError`.

---

## NWS — GeoJSON mapping

**API**: `https://api.weather.gov/alerts/active` — GeoJSON FeatureCollection.

**Edge cases**:
- NWS occasionally returns `200 OK` with a Problem object instead of a FeatureCollection. Validate `data.get("type") == "FeatureCollection"` before parsing.
- Pagination via `pagination.next` is unlikely for zone-filtered queries; follow up to 5 links as a defensive cap.
- In tracker/GPS mode, round coordinates to 4 decimal places (~11 m) before `?point=` to improve CDN cache hits. Always make the request — alerts change continuously.

**Field mapping**:

| NWS GeoJSON field | CAPAlert field |
|---|---|
| `features[].id` / `properties.id` | `url`, `identifier` |
| `features[].geometry` | `geometry` |
| `properties.event` | `event` |
| `properties.messageType` | `msg_type` |
| `properties.status` | `status` |
| `properties.scope` | `scope` |
| `properties.category` | `category` |
| `properties.urgency` | `urgency` |
| `properties.severity` | `severity` |
| `properties.certainty` | `certainty` |
| `properties.response` | `response_type` |
| `properties.sent` / `effective` / `onset` / `expires` / `ends` | same-named fields |
| `properties.headline` (fallback `parameters.NWSheadline[0]`) | `headline` |
| `properties.description` / `instruction` / `note` / `web` | same-named fields |
| `properties.areaDesc` | `area_desc` |
| `properties.affectedZones` | read for marine classification only; the code set equals `geocode.UGC` on every live alert (333/333, 2026-10-07) |
| `properties.geocode` (all schemes, keyed as published) | `geocodes` — see *Area geocodes* |
| `properties.eventCode` (`NationalWeatherService`, `SAME`) | folded into `parameters` under those names, list-valued like every NWS parameter; the feed's own parameters win on collision (#292) |
| `properties.parameters.VTEC` | `parameters["VTEC"]`; `nws_conventions._parse_vtec` reads it back for severity, identity and the re-issue key |
| `properties.sender` / `senderName` | `sender` / `sender_name` |
| `properties.references` | `references` (`replacedBy` / `replacedAt` are not carried; `references` is the supersession signal for every provider) |
| `properties.parameters` | `parameters` (full dict, plus the event codes above) |

---

## ECCC — NAAD Atom mapping

**API**: two NAAD GeoRSS hosts (national, client-side filtered) — `https://rss.alertready.ca/` (sanctioned) and `https://rss.naad-adna.pelmorex.com/` (legacy). NAAD migrated April 2026 from pelmorex to alertready per the System Governance Council — an intentional domain rebrand off the Pelmorex name, both feeds maintained concurrently for ~6 months (legacy host announced to sunset ~late Sept 2026; still serving on 2026-11-16). Since 0.2.0 the GeoRSS feed is the **backfill** source: ECCC ingests in real time from the NAAD streaming feed by default (see *NAAD streaming* below), and the GeoRSS poll seeds the set on startup/reconnect + a periodic safety resync. The streaming path is **unaffected** by the host union below — it reads the TCP socket, not GeoRSS.

**Host union (issue #38)**: neither host alone is complete. Simultaneous samples (2026-07-23) showed `rss.alertready.ca` retains ~48 h of history but persistently omits ~10 live `status=Actual` alerts at any moment that pelmorex carries (one OID absent across 110 of 179 probe samples, ~11.5 h); `rss.naad-adna.pelmorex.com` retains only ~13.5 h and drops older alerts alertready still serves. The `CONF_FEED_SOURCE` option (`feed_source`, ECCC options flow, default `auto`) selects the source: `auto` fetches both hosts and unions their entries; `alertready` / `pelmorex` pin a single host as an escape hatch. An absent option means `auto`, so existing entries get the fix with no reconfigure. Hosts are fetched sequentially in `NAAD_FEED_UNION_ORDER = ("alertready", "pelmorex")` and their entries concatenated in that order; per-host failure is tolerated (one warning per streak per host), and only an all-hosts failure raises `ProviderError`. When pelmorex retires it simply fails every poll and is skipped — removing it is a cleanup, not an outage. **The alertready gap closed on 2026-10-02.** Of 2,447 samples from then to 2026-10-27 (`scripts/naad_feed_diff.py`, every 15 min), five alerts were missing from alertready, each for a single sample and none Extreme, which is propagation lag rather than the July omission set. The union now guards against a regression instead of covering a known gap, and the regression has happened once (issue #427). **alertready stalled on 2026-11-06**: from 13:07Z to 18:07Z it answered 200 but took no new alerts, and the set only pelmorex carried climbed from 1 to 27 Actual/Public alerts, three of them Severe (two orange snowfall warnings among them), before alertready caught up in one sample at 18:22Z. One fog advisory was also absent from alertready in 58 samples between 2026-11-05 07:22Z and 2026-11-06 12:37Z. This is a different failure from July's, a feed that stalls and catches up rather than one that omits, and none of the missing alerts was Extreme. It reaches polling entries only; with alertready alone one would have been up to five hours late on a Severe warning. So both hosts stay in `auto` for as long as the legacy one serves. The sampler's `missing_from_new_total` counts every differing id while its detail list keeps Actual/Public ones only, hence 52 samples on 2026-10-22/23 that count one id and list none: a `status=Test` message, which the provider's status pre-filter drops anyway (the log keeps no id for it; a Pelmorex test sent at 21:14Z on the 22nd, eight minutes before the first such sample, fits). (Note: the alertready Atom `<id>` authority is `rsstrainingdqs.alertready.ca`; that is the feed-generator instance's tag-URI authority, not a per-alert test marker — all its entries carry it and resolve to the same alerts pelmorex serves — so it is *not* filtered on.)

**Sunset repairs (issue #163)**: the legacy host's retirement (announced for ~late Sept 2026, not yet happened on 2026-11-16) takes the union with it, and the entries that depend on the union are the ones with streaming turned off — a loss that would otherwise be one log line. Two repairs issues (`issues.py`) are raised per entry from its configuration alone: `eccc_streaming_off` (the GeoRSS index degrades to alertready alone, whose omission set was open when this shipped and closed on 2026-10-02, and which stalled for five hours on 2026-11-06; the store keeps a missing alert `stale` until its `expires`, but a polling entry misses whatever the feed leaves out, an all-clear included) and `eccc_feed_source_pelmorex` (every fetch fails: polling entries go unavailable, streaming entries lose backfill and resync). They are raised whenever the config matches, with no sunset detection: the union is already the only thing making the index complete, so both recommendations are correct today, and a detector would buy a few weeks of silence for a state machine. Sync is idempotent and runs at entry setup (before the first refresh, so a dead pin still gets its card), in the update listener (a `feed_source` change reloads nothing), and on entry removal. The issues are fixable: `repairs.py` — the platform file the repairs component loads lazily, and the only module that imports it — carries a confirm flow per issue that writes the recommended option (`streaming: true` / `feed_source: auto`); the options write fires the update listener, which re-syncs and reloads or refreshes as usual. A user who chose polling deliberately has Home Assistant's *Ignore* on the card.

**Cross-host deduplication** happens in two stages so the union costs no extra CAP-body fetches. First, at the **envelope** stage in `_collect`: after an entry survives the status + region pre-filter, the first survivor per CAP OID (`_entry_oid`, read from the Atom `<id>`'s `urn:oid:…`) wins — so a cross-host duplicate is collapsed to the first host in union order (**alertready**), whose CAP body is fetched over HTTPS rather than pelmorex's plain HTTP. Dedup runs on *survivors*, not raw entries, because entries of one document are per (language × area group) with *different* polygons — collapsing before the region test could keep an area group the user is not in and drop a document their own group matched (the issue #45 shape). Second, `build_alerts_from_cap_docs` de-duplicates the parsed docs by CAP `<identifier>` as before, covering feeds whose ids carry no OID (`_entry_oid` fails open to the whole `<id>` there).

**Feed shape**: each Atom `<entry>` links to a per-entry CAP XML document via `<atom:link rel="alternate">`. The link may carry `type="application/cap+xml"` (legacy) or no `type` at all (alertready.ca), so `_pick_cap_link` resolves it by MIME type when present and falls back to the `.cap`/`.xml` href extension otherwise. The CAP file is the authoritative source for all `CAPAlert` fields. The Atom envelope is used for: (1) pre-fetch filtering — the `status` category and the `<georss:polygon>` are evaluated before the CAP file is fetched, avoiding bandwidth waste (GPS mode point-in-polygon; province mode a coarse polygon-bbox vs province-bbox test); (2) the Atom `<id>` element supplies `CAPAlert.url`. All CAP-1.2 fields (`identifier`, `sent`, `effective`, `onset`, `expires`, `headline`, `description`, `instruction`, `references`, etc.) come from the CAP body. Note: the alertready.ca envelope no longer carries the `geocode`/`areaDesc` categories the legacy feed had, so province cannot be *confirmed* pre-fetch — the envelope bbox is a coarse gate only, authoritatively confirmed from the CAP body afterwards — see Location matching.

**Feed shape (measured)**: the envelope emits **one Atom `<entry>` per (language × area group)**, not simply twice per alert. ECCC segments a single CAP document into one `<info>` block per (language × area group), and the envelope mirrors that: a national snapshot taken 2026-07-22 carried 211 entries for 100 CAP documents (78 documents × 2 entries, 11 × 4, 11 × 1). Every entry of one document points at the **same** `rel="alternate"` CAP URL — the entries differ only in their `<georss:polygon>`, `language=` category, and a title suffixed `in effect` / `en vigueur` / `ended` / `terminé` / `changed`. Because they share a body, the GeoRSS path parses the same document several times; `build_alerts_from_cap_docs` de-duplicates by CAP `identifier` so the bilingual merge is not handed the same document twice.

Bilingual — each document carries both an `en-CA` and an `fr-CA` `<info>` block for each area group. The provider merges language siblings using a language-independent bilingual key and stores the alternate-language content in `headline_alt` / `description_alt` / `instruction_alt` / `language_alt`. The **preferred language always becomes primary** — it is read from the CAP body directly, never from the Atom entry's `language=` category (that is an artefact of feed ordering, not a user preference).

**Lifecycle**: CAP `<references>` is parsed to build a revision chain. Within a poll, `resolve_chain_leaves` (in the shared `cap.py` module) drops superseded revisions (alerts whose `<identifier>` appears in another alert's `<references>` list). Only the leaf revision (the current UPDATE) is exposed. Across polls, the `AlertStore` detects cross-poll supersession when an incoming alert's `<references>` contains the CAP `<identifier>` of a disappearing previous-poll alert — it fires `incident_updated` instead of `incident_removed`.

**Termination is never carried by `msgType`.** ECCC keeps `msgType=Update` when an alert ends and leaves up to an hour of `<expires>` on the clock; the end-of-life signal lives in the per-area-group `Alert_Location_Status` CAP parameter instead. In the 2026-07-22 sample only 1 of 92 `Actual` documents was ever a `Cancel`, and that came from a non-ECCC sender:

| `Alert_Location_Status` | urgency | meaning | `expires − sent` |
|---|---|---|---|
| `active` | Future / Immediate / Expected | in effect | median ~16 h |
| `ended` | `Past` | ended for that area group | ~1 h |
| `cancelled` | — | forecaster stopped it early; the same all-clear to a consumer (observed live 2026-08-23, issue #172) | — |
| `transitioned_out` | Immediate | area moved to a *different* alert (arrives as its own document) | ~0 h |
| absent | — | non-ECCC sender (Amber, flood, 911) | — |

Both a `1.0:` and a `1.1:` layer of the parameter occur (`1.1` preferred when both are present). The provider reads it via `_location_status` into `CAPAlert.lifecycle_status`; `normalize._compute_phase` maps `ended`/`cancelled`/`transitioned_out` to `phase=cancel` while `expires` is still in the future and `phase=expired` once it has passed (issue #95), so the store retires the entity and fires `incident_removed` with a true terminal phase.

The tokens are not interchangeable either, and `phase` cannot express the difference — all of them end the alert early, but `transitioned_out` means the area moved to a *different* alert whose own `incident_created` is already carrying the news. The `eccc` entry in the convention table maps each token to a neutral reason (`ended` and `cancelled` → `ended`, `transitioned_out` → `superseded`) in `lifecycle_removal_reasons`, and `store._fire_event` publishes it as `removal_reason` on `incident_removed` (issue #108). The mapping's keys double as the terminal set `_compute_phase` tests against, so a token cannot retire an alert without declaring why. Independent of `phase` by design: `transitioned_out` documents carry `expires ≈ sent`, so most of them are already `expired` when they arrive. The same entry also declares a `superseded_by` hook (`eccc_superseded_by`), which parses the successor's CAP identifier out of the `Transitioned_Out_CAP_Reference` parameter; the store consults it only once the reason is `superseded` and publishes the result as `superseded_by` (issue #190). Measured to dangle in 18 of 27 cases, so the key is a hint that the successor may exist, and it is omitted whenever the parameter is absent or unparseable (see *events.md → `superseded_by`*).

**Area-group selection (`_select_region_info`)**: because a document holds an `<info>` block per area group, "the block for this language" is ambiguous the moment the document's areas are at different lifecycle stages. The rule is: among the blocks whose `<area>` matches the configured region, prefer a non-terminal one; if *every* region-matching block has ended, the alert is terminal here and that block is returned so its `lifecycle_status` retires the entity. Fail-open at every branch — an absent parameter is `active`, and no region-matching block means the document is skipped (not treated as terminal). Province mode keeps province granularity: an SGC prefix cannot distinguish sub-province areas, so "any in-province block still active ⇒ still active" is the intended reading — a false all-clear to users in the still-active part would be the worst failure. Streaming admission (`doc_matches_region`) is deliberately looser: it matches on *any* block, terminal included, so the update that ends a tracked alert is retained long enough for the rebuild to act on it.

**Location matching**:
- Province mode — **coarse pre-filter + post-fetch confirmation**. The alertready.ca envelope carries no geographic category, but every `status=Actual` entry still carries a `<georss:polygon>`. Fetching every national entry's CAP body just to read its province (~1800 alerts) cannot complete inside the poll timeout, so a coarse gate runs first: `_province_bbox_intersects` rejects an entry whose polygon bounding box does not intersect the configured province's box (`_PROVINCE_BBOX`, padded `_PROVINCE_BBOX_PAD_DEG = 0.5°`). Survivors' CAP bodies are then filtered authoritatively by the `profile:CAP-CP:Location:<version>` geocode (canonicalized to `SGC`, see *Area geocodes*): its first two digits are the StatCan SGC province/territory code (`_PROVINCE_TO_SGC`). SGC is preferred over the CLC prefix — present on effectively every alert and correct for water zones (all CLC `00…`, which carry no province). The bbox is deliberately generous (over-inclusion is cleaned up by SGC) and fails open: an entry with no parseable polygon, or an unknown province code, skips the gate and defers to SGC. CAP fetch failures fail closed (the alert is dropped, since province can't be verified without the CAP body). Bounded by the shared `CAPContentCache`, so steady-state re-polls are cheap.
- GPS / device-tracker mode — **pre-fetch gate + post-fetch confirmation**. Point-in-polygon against `<georss:polygon>` using a pure-Python ray-caster (no `shapely`; not in HA core) decides which CAP bodies are fetched; the CAP body's own `<area>` polygons are then the authoritative test (`_info_matches_region`). A body that fails to fetch is skipped for that poll, as in province mode: a metadata-only stand-in built from the envelope needed an id of its own, so the real alert arrived beside it and the stand-in was retained indefinitely (#370).
  - **CAM threat areas (issue #172)**. Since ECCC's Convective Alert Modernization (2026-08-11), severe thunderstorm and tornado warnings carry a forecaster-drawn threat polygon *alongside* the legacy zone polygons for every zone it touches, so the zone polygons are a superset of the threat. The threat `<area>` is the one whose geocode `valueName` starts with `layer:EC-MSC-SMC:DLC:`; `cap.py` keeps the per-`<area>` polygon ↔ geocode pairing in `CAPInfoDoc.areas` because the flat fields cannot express it. When a block carries threat areas with usable polygons, *they* are the point test and the zone polygons are ignored; a block with none (the pre-CAM shape, or a DLC area whose polygon failed to parse) stays on the all-polygons path, fail-open. The DLC geocode *value* is a per-area lifecycle token in the same vocabulary as `Alert_Location_Status` (`issued`, `continued`, `ended`, `cancelled`); a point covered only by a terminal threat area still matches, so the retiring document is admitted, and `build_alerts_from_cap_docs` writes that token into `lifecycle_status` (a non-terminal covering area wins over a terminal one). Province mode ignores threat areas: they are sub-province, and the zone areas' SGC codes remain the truth at that granularity. Since issue #178 the threat rings are also the published `geometry` (so `bbox` and `geometry_ref` follow): the flat union drew the storm as covering every zone it touches on a map card, and the zone rings remain reconstructible from the CLC/SGC geocodes while the freeform threat ring exists nowhere else. That selection applies in province mode too — the SGC rule decides the *match*, the threat rings decide the *shape* — and a block with no usable threat polygon keeps the all-polygons union. `_bilingual_key` stays on the flat polygon set, so CAM ids and the en/fr pairing are unchanged.

**Concurrency**: CAP XML is fetched with `asyncio.Semaphore(5)` for bounded concurrency. A shared `CAPContentCache` (LRU against a 64 MiB byte budget, Future-based in-flight coalescing, each waiter shielded so one caller's cancellation cannot cancel the shared fetch) lives on `hass.data[DOMAIN]` and is reused across polls. Since CAP files are immutable per URL (each revision gets a new URL), cached bodies need no TTL. Whether the host still serves one is another matter: a caller that has to see a withdrawal passes `revalidate=True` and a hit costs one conditional GET (BBK, below). XML parsing is offloaded to `loop.run_in_executor` so a Canada-wide storm with dozens of CAP files doesn't block the event loop.

**One index read per host, shared (issue #420)**: the index is national, so every ECCC entry reads the same document and differs only in what it keeps. Each entry has its own provider, and until #420 each downloaded and parsed both hosts itself. The feed state now lives in `_SharedFeeds`, one per HTTP session (Home Assistant hands every entry the same one): the ETag and body for conditional GETs, and the fetch of each feed URL that is running now. An entry that asks while a fetch runs waits for its result, shielded, and makes no request; one that asks afterwards revalidates against the shared ETag. What is shared is the parsed entries with their scope-independent fields already read (`_FeedEntry`: categories, links, OID, GeoRSS polygons as floats), so an entry's own pre-filter is only the bbox or point test. The download runs in its first caller, not in a task: if that entry is cancelled, the waiters fail that host for the cycle and retry like any feed failure, and nothing outlives a coordinator's timeout. Measured on the dev box on 2026-11-15, four ECCC entries, three boots each: a province with 83 to 85 live documents went from 23.0 / 23.1 / 24.7 s for its cold boot fetch to 17.1 / 19.6 / 18.7 s under the 30 s timeout, one with 9 from 13.7 to 18.0 s down to 8.9 to 11.0 s, and index downloads per boot from eight to two (30 MB to 7.5 MB). Sharing the download alone moved nothing: four pre-filters parsing the same polygons in four threads took 3.4 s against 0.44 s for one, which is where the time went until the parse was shared too. What remains for the busy province is one pass over the two hosts (7 to 9 s), the CAP bodies five at a time (6 to 7.5 s) and their parse (about 2 s).

**XML parsing**: `defusedxml.ElementTree` — already an HA core dependency.

**Field mapping (two-tier)**:

*Atom-sourced:*

| NAAD Atom field | CAPAlert field |
|---|---|
| `<atom:id>` (entry) | `url` |
| `sha256(sender + sent + CAP-CP_eventCode + polygon_hash)[:12]` | `id` |

*CAP body-sourced (all other fields):*

| CAP field | CAPAlert field |
|---|---|
| `<identifier>` | `identifier` |
| `<sender>` | `sender` |
| `<sent>` | `sent` |
| `<status>` | `status` |
| `<msgType>` | `msg_type` |
| `<scope>` | `scope` |
| `<references>` (flattened to identifier strings) | `references` |
| `<info>/<language>` | `language` |
| `<info>/<category>` (first value) | `category` |
| `<info>/<event>` | `event` (title case as issued, e.g. `Freezing Drizzle Advisory`) |
| `<info>/<urgency>` / `<severity>` / `<certainty>` | same-named fields |
| `<info>/<effective>` / `<onset>` / `<expires>` | same-named fields |
| `<info>/<senderName>` | `sender_name` |
| `<info>/<headline>` / `<description>` / `<instruction>` | same-named fields |
| `<info>/<web>` (fallback: Atom `text/html` link) | `web` |
| `<info>/<area>/<areaDesc>` | `area_desc` |
| `<info>/<area>/<polygon>` | `geometry` (GeoJSON Polygon or MultiPolygon; a CAM block's threat rings only — see *CAM threat areas*) |
| `<info>/<eventCode>` blocks merged into `parameters` | `parameters` |
| `<info>/<parameter>` blocks | `parameters` (merged; parameters win on key collision) |
| `<info>/<area>/<geocode>` (all schemes, keyed by `valueName`) | `geocodes` (`CLC`, `SGC` canonical) — see *Area geocodes* |
| `<info>/<parameter>` `Alert_Location_Status` (1.1 preferred over 1.0) | `lifecycle_status` (ECCC-native `active`/`ended`/`cancelled`/`transitioned_out`; drives `phase` and `removal_reason`; in GPS mode a terminal CAM threat-area token at the point replaces it, see *Location matching*) |

The mapped `<info>` is the region-matching block, preferring a non-terminal one — see *Area-group selection* above. CAP-CP profile codes (e.g. `profile:CAP-CP:Event:0.4 → freezing-drizzle`) flow through `parameters` under their `valueName` keys, the slot every provider's codes share. Every area geocode scheme in the CAP body lands in `geocodes` (see *Area geocodes*): `CLC` is the Canadian Location Code (province-numbered for land, `00…` for marine/water zones) and `SGC` the StatCan SGC code — the signal province filtering actually matches on, so a province mismatch is inspectable from the `geocodes` container on the entity.

## ECCC — NAAD streaming

**Default since 0.2.0.** The NAADS 2.0 LMD User Guide documents the TCP streaming feed — not the auxiliary GeoRSS feed — as the correct channel for 24/7 automated systems, and it removes the ~7 MB-per-poll GeoRSS transfer. ECCC streams by default; the `CONF_STREAMING` option (ECCC options flow, default on) is an operational escape hatch back to GeoRSS polling if the endpoint degrades. Toggling it reloads the entry.

**Endpoint**: `streaming.alertready.ca:8443` (TLS 1.3, no client cert, no subscribe handshake). The deprecated pelmorex `streaming1/2:8080` plain-TCP hosts are gated to registered LMDs and were announced to sunset ~Sept 2026 (still open on 2026-10-27) — not targeted.

**Client** (`providers/naad_stream.py`, `NAADStreamClient`): a standalone TLS client owning only the transport. The wire is a continuous byte stream of concatenated CAP-CP documents (XML declaration + `<alert>…</alert>`); the client reassembles complete `<alert>…</alert>` frames (bounded buffer guards a missing close tag), classifies heartbeats (`<sender>` starts `NAADS-Heartbeat`, `<status>System</status>`, emitted ≥ every 60 s), and hands raw alert-doc strings to the ingest (`providers/eccc_ingest.py`) — it parses no alert semantics. A read that returns no bytes within the heartbeat timeout doubles as the liveness watchdog and forces a reconnect; reconnects use bounded exponential backoff with jitter. The TLS connection is created through an injectable `connect` callable so it is unit-testable with a scripted reader. On each *reconnect* (not the first connect) it requests a GeoRSS backfill to recover alerts issued while disconnected.

**Ingest module** (`providers/eccc_ingest.py`, `NAADIngest`): the provider owns ingestion; the coordinator sees documents arriving. `ECCCProvider` implements `StreamingProvider` and builds the ingest for an entry whose options ask for it; the coordinator holds it as a `PushIngest`, starts and stops it, runs its backfill on the resync cadence, and stays the single source of truth for `data`, entity sync, store diffing, and availability. The ingest holds a live `dict[identifier → CAPDoc]` (`_live_docs`) guarded by an `_ingest_lock`, and every ingest rebuilds the `CAPAlert` list from that set through the shared `build_alerts_from_cap_docs` → `IngestHost.async_apply` (normalize → marine filter → geometry → `AlertStore.process`), so stream and poll converge on one pipeline (identical revision-chain resolution, bilingual merge, transition events). Three mutators — a streamed alert doc, a heartbeat (docs `[]`; the rebuild ages out expired alerts with no network I/O), and a backfill — are serialized by the lock. Docs older than 48 h are pruned from the live set (the NAAD feeds carry a rolling 48 h window). The GeoRSS `async_fetch_docs` is the backfill source, so the `_download_feed` truncation guard still protects it. Like `async_fetch` since #370, it has no metadata-only fallback: an entry whose CAP body cannot be fetched is simply omitted and picked up on a later backfill, since the live set is cumulative.

`last_update_success_time` is stamped only by the fetch-backed paths (the poll and either backfill), not inside `async_apply`, so heartbeat rebuilds do not advance it. It reports when data was last fetched and feeds diagnostics. The "Last updated" sensor reports `last_change_time` instead (issue #323): stamped inside `async_apply` on any path whose reconciliation fired or parked an incident event (the store's `transitions` count), so a heartbeat rebuild that issues or ends an alert advances it and a poll that changes nothing does not. The sensor is a `RestoreSensor` and seeds the coordinator from its saved state at boot, since the store starts empty.

**What enters the live set**: the socket carries every alert in Canada, so streamed docs are screened by `doc_matches_region` (`_admit`) *before* insertion — otherwise the set, and the rebuild it feeds on every stream event, would be sized by national volume rather than by the configured region. A doc that fails the region test is still kept when it references an identifier already tracked, so an update or cancellation can supersede an alert we hold even if its revised geometry no longer covers the user. Documents the status rule refuses (see *Message status*) are dropped in `build_alerts_from_cap_docs` — the GeoRSS path screens status on the Atom envelope before fetching a body, so the rule lives on the shared path where both sources hit it — and `_admit` applies `admits_doc` up front as well, because the references escape bypasses `doc_matches_region` entirely and a heartbeat's `<references>` lists recent alert OIDs. Heartbeats are `System`, which no option admits.

**Availability (issue #16)**: only a *backfill* drives `last_update_success`. The periodic `_async_update_data` backfill raising `UpdateFailed` flips entities `unavailable`; a transient socket disconnect, or a stream-triggered reconnect backfill that fails, does **not** — the last-known active set is retained while the client reconnects, avoiding availability flapping. Stream pushes therefore go through `IngestHost.push` (assign `data`, notify listeners) rather than `async_set_updated_data`: the latter asserts `last_update_success`, letting a heartbeat mark entities available while the authoritative backfill is failing, *and* resets the refresh timer, which would let ~60 s heartbeats defer the 30-minute resync indefinitely so it never ran.

**Reconnect backfill throttle**: a reconnect-triggered backfill is skipped when one ran within `NAAD_STREAM_BACKFILL_MIN_INTERVAL_S` (the old GeoRSS poll cadence, 300 s). The client's backoff only grows for connections that delivered *nothing*, so an endpoint that sends a heartbeat and then drops — or goes half-open, which the watchdog also scores as productive — reconnects every 60–130 s with the backoff pinned at its floor, and each reconnect would otherwise pay a full ~7 MB fetch. The floor bounds a flapping socket to no worse than the polling it replaced. The periodic resync is never throttled: that fetch is the availability signal.

**Repository recovery (issue #164)**: the one gap streaming has is socket downtime — measured over 7.5 days, 6 reconnects totalling 32.7 s offline and exactly one missed alert, an `ended` bulletin sent into a ~6 s reconnect window. The reconnect backfill is throttled as above and the alertready GeoRSS index omits live alerts daily, so neither was guaranteed to recover it, and after the pelmorex sunset the index is the weaker of the two. NAAD's own design closes it: every heartbeat carries `<references>` listing the last ten alerts published as `(sender, identifier, sent)` triples, and the NAADS 48-hour short-term repository on `cap.alertready.ca` — the LMD guide's sanctioned path for "automatic retrieval if an LMD missed an alert" — serves each at `{NAAD_REPOSITORY_URL}/{YYYY-MM-DD}/{sent}I{identifier}.xml` with `:`, `-` and `+` folded to `_` (`providers/eccc.py::repository_url`; 372/372 index links and 10/10 heartbeat references verified 2026-08-22, bodies present the instant they streamed). The client hands the raw heartbeat document to the ingest, which diffs the references against a **seen set** — every identifier received, admitted or not, from the socket, a backfill, or an earlier recovery, aged out on the same 48 h clock as the live set — and fetches the unseen ones through the shared content cache (`ECCCProvider.async_fetch_docs_by_reference`), then pushes them through `async_ingest_docs`, where `_admit` screens them by region exactly as if they had streamed. Seen is recorded *before* admission on purpose: the live set alone would make every out-of-region alert in the country look unseen and refetch it once a minute until it left the window. Steady state therefore fetches nothing; the first heartbeat after a (re)connect fetches what the window holds that the entry has not seen — up to ten bodies of ~20–160 KB, most discarded on admission — which also recovers, at startup, anything the GeoRSS seed omitted in the last few minutes. The fetch runs inline in the heartbeat callback under the entry timeout, so the read loop waits at most that long once per (re)connect. Two details from the probe: a few senders (Pelmorex test messages, Manitoba EMO — 14 of 658 alerts in a week) publish a local-offset `sent`, and none crossed midnight, so when the sent date and the UTC date differ both folders are tried in that order; and a reference the repository never serves is retried on `NAAD_REPOSITORY_FETCH_ATTEMPTS` heartbeats, then marked seen and warned about once, since a reference stays in the last-ten window for hours on a quiet night. Recovery does not stamp `last_update_success_time` — it is not the authoritative fetch — and diagnostics report the repository URL and a count of bodies recovered since setup (`stream.repository_recovered`). Cold-start enumeration stays impossible: the repository cannot list, see the roadmap.

**Observability**: the socket's state is surfaced as a diagnostic **Real-time stream** `binary_sensor` (`binary_sensor.py`, `BinarySensorDeviceClass.CONNECTIVITY`), created only for streaming entries — with the registry entry removed if streaming is later turned off, so it cannot linger as an unavailable orphan. Connectivity rather than a "last stream event" timestamp: Canada is often quiet for hours, so an idle healthy socket and a dead one produce the same timestamp, while `last_changed` on a connectivity entity gives "connected since" / "down since" for free. Like the Refresh button it is deliberately **not** a `CoordinatorEntity` — that base ties `available` to `last_update_success`, which would blank it exactly when a user is working out whether the socket or the backfill is the broken half. The client reports transitions through an edge-triggered `on_connection_change` callback (sync; it only flips a flag and notifies listeners), and `run()`'s `finally` publishes the disconnect even under cancellation. In the log, connect failures are transition-based: the first failure of a streak warns and names the consequence, recovery logs at `info`, repeats stay at `debug` — so a dead socket is visible without enabling debug, and a flapping one does not spam.

**Forcing a refresh**: each config entry gets a diagnostic **Refresh** button (`button.py`, all providers) whose press calls `async_request_refresh()` — a GeoRSS backfill when streaming, an early poll otherwise. It goes through the coordinator's debouncer so repeated presses cannot hammer the ~7 MB feed, and unlike the data entities it stays available across a failed update, which is when it is most useful. The equivalent service call is `homeassistant.update_entity` against any entity of the entry.

---

## MeteoAlarm — CAP JSON mapping

**API**: per-country aggregate JSON at
`https://feeds.meteoalarm.org/api/v1/warnings/feeds-{country-slug}` (one per
ISO 3166-1 alpha-2 code, slug table in `const.py::METEOALARM_COUNTRY_SLUGS`,
38 countries on the EUMETNET aggregator). There is no region endpoint,
`.../regions/feeds-{country-slug}` is 404 for every country, so regions are
read off the warnings feed (see *Region picker* below). One config entry per
country; users who want multiple countries add multiple entries.

**Unchanged feeds are not downloaded again (issue #446)**: the host sends no
`ETag` or `Last-Modified` and ignores `Accept-Encoding`, so a conditional GET
has nothing to work with. It does answer `HEAD` with an honest
`Content-Length`, and the body is byte-stable between changes: over 24 h at a
10-minute cadence (2026-11-11, all 38 countries) 160 of 5,361 consecutive
pairs differed, every one of them in length. So a poll asks `HEAD` first and
downloads only when the length differs from the body it kept, with a full
download every 3 h (`METEOALARM_FULL_REFRESH`) for the case that sample did
not contain. A `HEAD` that takes longer than `METEOALARM_HEAD_TIMEOUT` is
abandoned and the poll downloads. The body is kept per country and shared by
every entry on the session, as raw bytes (Germany's is about 10 MB), and
parsed again each poll, because what a warning becomes depends on the clock
and on the entry.

**Feed shape**: the warnings endpoint returns
`{"warnings": [{"alert": {...}, "uuid": "..."}, ...]}` where each `alert`
is a CAP-1.2 document containing one or more `info` blocks — typically
the local language and English. The provider picks the `info` whose
`language` 2-letter prefix matches the configured language (falls back to
`en`, then to the first block in document order) and stores one alternate in
`headline_alt` / `description_alt` / `instruction_alt` / `language_alt`: an
English block in another language when the document has one, else the first
other-language block in document order (`cap.alternate_info_index`, shared
with WMO, issue #154). Belgium publishes four languages and Denmark three, so
"the next remaining block" handed a French reader Dutch and a Dane
Greenlandic. Warnings the status rule refuses (see *Message status*) are
skipped at parse time.

A small equivalence table (`_LANG_EQUIVALENTS`) lets one prefix satisfy a
request for another, an exact match still winning. It holds a single group,
`{no, nb, nn}`: met.no tags its blocks with the Norwegian macrolanguage `no`,
which is not a Home Assistant locale, so a Norwegian install — whose
`language` option resolves to `nb` or `nn` — read English until the group was
added (issue #79). The other feed languages no HA locale can reach (`cnr`,
`rm`, `kl`) have no locale to be reached *from*, so they get no group.

**Location matching** (mutually exclusive, picked in the config flow):
- **Country-wide** — return every `Actual` warning for the country.
- **GPS polygon** — parses each warning's `area.polygon` (CAP whitespace-
  separated `lat,lon` pairs) into a GeoJSON ring and keeps warnings whose
  ring contains the configured point. Fails loud with `ProviderError` when
  the page has warnings but none carry polygons (the country does not
  publish per-warning geometry); matches the ECCC GPS-mode contract.
- **Region picker** — multi-select of region codes. Feeds carry a mix of
  area-geocode schemes across countries (`EMMA_ID` for most, `NUTS3` for
  FR/BG/RO/MK, `NUTS2` for HU/BE; sub-region cell schemes `WARNCELLID`/`CISORP`
  co-occur with these). A single scheme-priority resolver
  (`METEOALARM_REGION_SCHEMES = ("EMMA_ID", "NUTS3", "NUTS2")`, `areaDesc` as
  last resort) drives **both** picker population and the per-warning filter, so
  the value stored in `CONF_REGIONS` and the value matched at fetch time are
  always the same scheme for a given feed. Eleven countries (CH, EE, IE, IL,
  LU, NO, SE, SI, UA, UK, LV) publish no region-selectable scheme at all and
  land on the `areaDesc` fallback in both places.

  The list is derived from the **warnings feed**; there is no regions endpoint
  to consult. `feeds.meteoalarm.org/api/v1/regions/feeds-{slug}` is 404 for all
  38 countries, the official successor `api.meteoalarm.org/metadata/v1` needs a
  re-user API key an integration cannot ship, and the public endpoint behind
  meteoalarm.org's own map keys areas by internal UUID rather than by any CAP
  geocode (all verified 2026-08-04). Deriving from warnings is not the
  degradation it reads as: members publish green/no-warning entries for every
  area, so a live feed enumerates the country's full administrative tree —
  measured the same day at DE 408 regions, PL 383, ES 233, CZ 206, CH 151,
  AT 116, FR 90, SK 72. Only Iceland and Malta named nothing, and the flow
  aborts with `no_regions_available` there rather than offering an empty form.

  A **static bundled catalog was considered and rejected**: it would have to be
  per-country namespace-aware (an `EMMA_ID` entry for a `NUTS3` or `areaDesc`
  country produces a selection that silently matches nothing), and the only
  public `EMMA_ID` list is GPL-3.0 and stale against live feeds (0 of 206 codes
  matched for CZ, 0/28 BG, 0/42 RO, 0/7 HU, 4/90 FR).

  Harvesting reads **one `<info>` block per warning**, chosen by the configured
  language via `_pick_info_blocks` — the same selection `async_fetch` makes.
  Reading every block instead would offer each region once per published
  language, and for the `areaDesc` countries those repeats are distinct codes
  no de-duplication can merge (Norway offered 26 entries for 13 regions before
  this). One consequence to know: for those countries the stored code *is* a
  localized string, so changing the language option after setup can leave a
  stored selection matching nothing. Reconfigure harvests in the configured
  language, so the fix is a re-pick.

  An area may publish **several region codes under one `areaDesc`** — FMI names
  four sea areas in a single string with one `EMMA_ID` per area — and the filter
  matches on all of them, so the picker offers all of them (#48). Labels come
  from the most specific source that stays honest: per-code names when the
  description splits 1:1 with the codes (including the Czech
  `Kraj (Okres, Okres, …)` shape), the block name qualified by the code
  (`Kreis Göttingen (DE151)`) when the description carries a single name for
  several codes, and the bare code when neither mapping holds. Single-code
  areas skip the derivation entirely, so names that contain a comma or
  parentheses (`Ibiza y Formentera (Illes Balears)`) are untouched.

  The derived list can only name regions that a **currently live warning**
  mentions, so the selector accepts typed-in codes; reconfigure carries stored
  codes forward even when the current fetch doesn't offer them. Selected
  `code → label` pairs are persisted as `CONF_REGION_LABELS` so the device
  title can show readable region names (e.g. `MeteoAlarm DE — Bavaria +2`)
  without re-fetching; a code with no known name maps to itself.

**Severity**: when an `info` block carries an `awareness_level` parameter
(format `"N; color; Label"`, e.g. `"3; orange; Severe"`), the color token
is mapped to canonical severity (`yellow` → moderate, `orange` → severe,
`red` → extreme, `green` → unknown). EUMETNET members publish color
reliably while CAP `<severity>` is often blank or inconsistent, so color
is the authoritative signal here. When `awareness_level` is missing or
malformed, falls back to lower-cased CAP `severity` via the standard
non-NWS branch. The full `awareness_level` string is preserved verbatim
in `parameters` for cards that want the numeric tier or label.

**Identity**: dispatched per sender. Every authority **except the episode
dialects** uses `sha256(cap.identifier)[:12]` (falling back to the warning
`uuid` when the identifier is missing) — there, identifier collisions across a
poll are genuinely-distinct concurrent warnings (e.g. Italy/Austria publish one
region-and-time-window warning each), so the per-message identifier is the
correct key.

MeteoFrance is the exception (issue #37): its CAP `identifier` embeds a
per-message issue timestamp, so every re-issue of the same logical warning mints
a fresh identifier — hashing it spawned a duplicate entity each poll. For
`sender == vigilance@meteo.fr` the id is instead a content key
`sha256("{sender}|{event_key}|{region_key}|{window_key}")[:12]` where:

- `event_key` = the leading numeric token of `awareness_type` (language-
  independent phenomenon code; falls back to the casefolded `event`),
- `region_key` = the sorted resolved region codes — in region-picker mode
  scoped to the *intersection with the configured regions* (so a fixed
  department is stable even as other departments enter/leave the bulletin);
  the full resolved set otherwise,
- `window_key` = the `YYYY-MM-DD` date of `onset` (then `effective`, then
  `sent`) — the forecast day. **Empty for a merged episode** (see below); it
  survives only as a tie-breaker when one region and phenomenon somehow carry
  two live, non-adjacent runs.

Severity/color (`awareness_level`) is deliberately excluded so an orange→red
escalation updates the existing entity rather than spawning a new one. Existing
MeteoFrance entities recompute once on upgrade (stale ones are safe to delete);
all other authorities are byte-for-byte unchanged.

The same content key (`conventions.episode_id`) mints every **shipped** id for
an episode dialect, MeteoFrance and FMI alike, because the merge recomputes it
last. What differs is only what happens *before* the merge: MeteoFrance declares
an `identity` hook so pre-merge records already carry the content key (its
green-marker drop depends on a marker and its bulletin hashing alike), while FMI
declares none and carries the identifier hash until the merge replaces it.

**Episode merge**: two EUMETNET members publish one continuous warning as a
*chain of messages* — MeteoFrance one per calendar day, FMI one per window — and
with a window component in the id each chain became one entity per message, the
id rolling over mid-episode. That is the defect reported in #37 (MeteoFrance)
and #98 (FMI). Chaining is each service's deliberate product model, not a feed
quirk: the vigilance map is two panels, today and tomorrow, each department
colored per day. The defect was in this integration's 1:1 mapping of that model
onto durable HA entities, and the merge re-maps it rather than corrects it.

The pipeline that collapses a run of messages into a single alert, keyed
*without* the window component, is **one implementation** shared by both
senders. Only the predicate deciding which consecutive messages are one episode
differs, and that predicate is the declared field of a
`meteoalarm_conventions.EpisodeDialect`:

- **Region-picker mode explodes first**, into one alert per configured region, so
  the episode key is `(sender, phenomenon, one region)`. This is what makes it
  stable: the *set* of regions a message covers moves from message to message — a
  France thunderstorm bulletin was measured going from 83 departments to 54, and
  the sampled FMI wildfire chain grew from one region to five — so any
  set-derived key, including an intersection with a multi-region config, would
  split the episode anyway. It also replaces an `area_desc` listing up to 83
  departments with the one the user selected. The split is per *region entry*,
  not per `<area>` block, because the two senders package areas differently:
  France publishes one block per department (one name, one NUTS3 code) while FMI
  packs every warned region into a single block holding N `EMMA_ID` codes and an
  `areaDesc` naming all N. The entries come from the provider's own region-picker
  resolver (`_region_entries`), so an exploded entity's name is the label the
  user selected, by construction.
- **The most severe message supplies the content wholesale**, tie-broken to the
  earliest onset; `onset`/`expires` widen to span the run. Blending fields would
  let the record contradict itself, since `severity_normalized` derives from
  `awareness_level` and the icon from `event`. Per-message truth goes to the
  `episode_days` attribute (`date`, `onset`, `expires`, `severity`,
  `awareness_level`, `event`, `headline`, `area_desc`), which stays absent for a
  single-message run because it would only restate the alert's own fields.
- **Finished messages are dropped before merging.** Without that, a finished run
  and an upcoming run for the same key collide on the window-free id, and the
  alert store — which keys by id — would silently drop one. This makes the
  provider clock-dependent, so `async_fetch` takes an injectable `now`.
- **The second and later runs re-add their first message's window** to the key,
  so two live runs of one phenomenon and region can never collide. The window is
  keyed at the dialect's own granularity (`EpisodeDialect.window_key`), which
  must be exactly as fine as its run rule can cut: the forecast day for
  MeteoFrance, whose re-issues move the onset time within a stable day; the
  verbatim `onset`/`expires` pair for FMI, whose runs can split sub-day and
  would otherwise collide two disjoint same-day advisories onto one id.
- **A run keeps the id it was first listed under** (#496). An id derived from
  one poll cannot do that: when the first run finishes and leaves, the second
  is the first one listed and would take the window-free id, an hour or a day
  before its own start, while the id the store tracked it under went absent.
  So the provider remembers each id it handed out with the run's window
  (`conventions.EpisodeClaims`), and a run whose window overlaps or touches a
  remembered one keeps that id. A claim is forgotten one poll after its window
  closes, which is the poll the store needs to end the finished run before a
  new run can be given its id. The memory is the provider instance's, and it
  crosses a restart or a reload in the entry's restore file: a provider that
  implements `RestorableProvider` has its `export_state` saved beside the alert
  records and handed back through `restore_state` before the first fetch. The
  poll time is saved with the claims, so they age across the downtime as if
  nothing had stopped. With no file, or one that cannot be read, the provider
  mints as on a first poll. NWS local mode uses the same file for how far each
  alert is from the entry's position (#430): an alert that leaves the feed while
  Home Assistant is down is held to its expiry, and without its place it would
  count as at the position until then.
- **Country-wide mode keeps the full-set key** and therefore still splits an
  episode when the footprint moves. Known limitation for both senders, accepted
  because exploding per region there would turn France into roughly 150 entities.

**The run rule per sender** is the one thing that could not be shared:

- *MeteoFrance — consecutive forecast days.* Messages are grouped by the
  `YYYY-MM-DD` of `onset`, and a gap of more than one calendar day starts a new
  run, read as a genuinely separate episode. That has never been observed live
  (0 of 227 samples), so the reading is unproven; getting it wrong degrades to
  two entities rather than losing anything. Two messages on one day are resolved
  by `(severity, sent)` — severity first, so send order can never seat a weaker
  record.
- *FMI — contiguous windows.* Sorted by onset, a message joins the current run
  when it starts at or before the run's furthest reach. A message whose onset
  cannot be parsed is contiguous with nothing and gets its own run.

Applying MeteoFrance's rule to FMI would be actively wrong, which is why the
predicate is declared rather than unified. FMI does not publish one message per
day: two `FI809` wind advisories were live for the same day an hour apart
(09:00–21:00 and 22:00–00:00), and a calendar-day collapse would keep one and
silently discard the other — with its `(severity, sent)` tie-break unable to
even choose, because FMI stamps a whole batch with a single `sent` (12 of 23
sampled warnings shared a timestamp to the second). The converse fails too:
MeteoFrance re-issues a forecast day with `onset` clipped to the issue time, so
two re-issues of one day *overlap*, and a contiguity rule would merge them into
a bogus two-day episode with `onset` widened back to the superseded issue time.

Measured against a live France feed at a fixed instant: 256 entities across 88
departments become 149, the most any one department carries drops from 6 to 3,
and no (department, phenomenon) cell is lost. On Finland (sampled 2026-08-05) a
nine-message wildfire chain, most of it ending exactly at the midnight the next
message starts on, becomes one entity per configured region.

A horizon/outlook filter was considered and **rejected** — the merge subsumes it.
Live depth is two forecast days, not the four the J/J+1/J+2/J+3 framing suggests
(the larger figure counted superseded messages), and both days are collapsed
rather than hidden.

MeteoFrance entity ids change once on upgrade for a second time; stale entities
are safe to delete. FMI entity ids change once, for the same reason.

Two FMI behaviours are **out of scope** and left as-is. Its identifiers embed an
issue timestamp with an otherwise-stable token, so a re-issue that *moves* the
window (rather than extending it) still mints a fresh entity — a supersession
the merge does not model. And Finland publishes no green/no-warning entries, so
the warnings-derived region picker can only enumerate regions with a live
warning, unlike DE/PL/ES where it lists the full administrative tree.

**MeteoFrance "no warning" markers**: MeteoFrance encodes green/no-warning as an
`Actual` message with a degenerate window, in two shapes — `expires < onset`
(supersede marker, where `expires` carries the *replacement's* issue time) and
`expires == onset` (zero-length). Roughly three quarters of a live France feed is
one shape or the other. Neither is a warning, but both carry the same `event`
text, `awareness_type`, and areas as the bulletin they refer to, so the content
key above — which excludes severity by design — hashes a marker and its bulletin
to the *same* id. Since `AlertStore.process` keys incoming alerts by id, whichever
arrived last won, and a green marker could silently displace a live warning
(observed: markers and bulletins issued 2 seconds apart, so the outcome hung on
upstream send order).

Both shapes are therefore dropped for `sender == vigilance@meteo.fr` before any
mode filter, via `expires > onset` on parsed timestamps. The comparison must stay
strict: a zero-length marker's `expires` is a *future* day boundary, so no
`expires <= now` liveness check catches it. An absent or unparseable window fails
open (the warning is kept) so a feed format change can never silently drop real
alerts, and the rule is gated on the sender — the convention is unverified for
other MeteoAlarm authorities, whose degenerate windows are left alone.

**Where the dialects live** (issues #88, #98): all four MeteoFrance rules above —
identity, the marker drop, the region explode, the episode merge — are declared
by the `meteoalarm/vigilance@meteo.fr` entry in
`providers/meteoalarm_conventions.py`, not branched on
in the provider. Identity and the marker drop are per-alert callables
(`identity`, `keep`); the two that are list-shaped are `PipelineStage` entries
bound to the `explode` and `merge` slots. The provider owns the order and runs
the slots:

```
construct → [identity] → [explode] → [keep] → mode filters → [merge] → return
```

`meteoalarm/cap@fmi.fi` declares the same two stages via
`episode_stages(FMI_EPISODES)` and nothing else: no `keep` (Finland publishes no
green/no-warning markers to drop) and no `identity` (the merge re-mints every
shipped id; MeteoFrance's identity hook is load-bearing there only because of the
green-marker collision FMI does not have). Registering a third such sender is a
table entry plus a run rule.

Sender-scoped entries *replace* the provider's rather than layering on it, so
both entries restate the MeteoAlarm `awareness_level` severity derivation. A
stage receives the whole batch and passes through what is not its sender's,
which keeps a dialect's own ordering intact and lets two dialects coexist in one
page.

**Field mapping**:

| MeteoAlarm JSON path | CAPAlert field |
|---|---|
| `warnings[].uuid` | identifier-fallback source for `id` (senders with no episode dialect) |
| `warnings[].alert.identifier` | `identifier`; primary source for `id` (senders with no episode dialect) |
| `warnings[].alert.sender` | `sender` |
| `warnings[].alert.sent` | `sent` |
| `warnings[].alert.status` | `status` (warnings the status rule refuses are skipped) |
| `warnings[].alert.msgType` | `msg_type` |
| `warnings[].alert.scope` | `scope` |
| `warnings[].alert.references` | `references` (identifiers only); how an Update supersedes its predecessor, which under the row's `ABSENCE_ENDS` would otherwise end as a cancel |
| `alert.info[].language` | `language` (primary), `language_alt` (alt block) |
| `alert.info[].event` | `event` |
| `alert.info[].category[0]` | `category` |
| `alert.info[].urgency` | `urgency` |
| `alert.info[].severity` | `severity` |
| `alert.info[].certainty` | `certainty` |
| `alert.info[].responseType[0]` | `response_type` |
| `alert.info[].onset` / `expires` | same-named fields |
| `alert.info[].senderName` | `sender_name` |
| `alert.info[].headline` / `description` / `instruction` / `web` | same-named fields |
| `alert.info[].parameter[]` (valueName/value pairs) | `parameters` dict |
| `alert.info[].area[].areaDesc` | `area_desc` (joined across area blocks) |
| `alert.info[].area[].geocode[]` (all schemes, keyed by `valueName`) | `geocodes` — scheme-keyed container (`{"EMMA_ID": (...), "NUTS3": (...)}`); drives the region-picker filter. MeteoAlarm publishes no `SAME` scheme, and `EMMA_ID` is not relabeled as one (#24) |
| `alert.info[].area[].polygon` | `geometry` (GeoJSON Polygon or MultiPolygon, lon/lat) |
| `sha256(identifier)[:12]` (or `sha256(uuid)[:12]` fallback) | `id` — replaced by `conventions.episode_id` for an episode dialect |

---

## WMO CAP — Severe Weather Information Centre (SWIC)

**API**: per-source RSS 2.0 feed at
`https://severeweather.wmo.int/v2/cap-alerts/{source-id}/rss.xml`. Source IDs
follow `{country}-{agency}-{lang}` (e.g. `mx-smn-es` for Mexico's SMN Spanish
feed). One config entry per source; users wanting multiple sources add multiple
entries. Covers countries without a dedicated provider (Mexico, Brazil, Japan, …).

**Source dropdown** (config flow only — never touched at poll time): populated
from the live SWIC registry at `https://severeweather.wmo.int/v2/json/sources.json`
via `wmo.fetch_wmo_sources` (mirroring `meteoalarm.fetch_regions_for_country`).
Nothing is filtered: since #210 every record resolves to a feed the provider
can poll (the authority's own, plus the mirror for the two sources it still
serves), and a source whose feeds are all dead is reported by the source
step's validation rather than hidden. There is **no** cross-provider uniqueness
filtering: feeds also served by MeteoAlarm or NWS are listed too, since
`custom_value` would bypass any such filter anyway and the dedicated providers
are merely *recommended*, not enforced (the field description points EU/US
users at them and notes that US alerts fetched via WMO hash the CAP
`<identifier>` rather than VTEC, so their entities churn across NEW→CON→CAN).
On any fetch/parse failure the flow falls back to the static
`const.py::WMO_SOURCE_NAMES` catalog (verified entries), so setup never
hard-fails.

**Feed shape**: the envelope is an index, not the payload. The mirror, the
cap-sources bucket and about half the national hosts publish RSS 2.0, where
each `<item>` carries a plain-text `<link>` to an individual CAP 1.2 XML
document; the other half (DWD, Belhydromet, …) publish Atom, where the URL is
a `<link href>` attribute and `_atom_entry_href` prefers a link typed
`application/cap+xml` over the `alternate`. `_parse_feed_links` reads both.
The provider fetches the feed, extracts the per-item links, then fetches and
parses each CAP file — the CAP body is the authoritative source for every
`CAPAlert` field. WMO feeds ship one language per source, so there is no
bilingual merge: `headline_alt` / `description_alt` stay empty.

**Feed sources (issues #210, #333)**: two feeds can carry a source. The
registry record's `capAlertFeed` names the feed the authority publishes
itself: a folder on WMO's `cap-sources` S3 bucket for ~120 language feeds
(~61 records), a national host for the ~42 others, and MeteoAlarm or NWS for
the rest. The SWIC mirror served `…/cap-alerts/{source_id}/rss.xml` beside it
until SWIC retired those feeds on 2026-10-08 (confirmed 2026-10-22, no
replacement); 138 of 140 ids answer 404 and only `cn-cma-xx` and `au-bom-en`
still serve. Before that the mirror was the feed every entry polled, a copy
that could lag or drop files with nothing in the feed to say so (*Mirror lag*
below), which is why #210 added the authority feed as a union rather than a
detected fallback.

`feed_source` (`CONF_FEED_SOURCE`, WMO options flow, default `auto`): `auto`
reads the authority feed first and the mirror second and unions them by CAP
`<identifier>`, so an alert both carry keeps the authority's copy and its
`url`. A mirror 404 beside another feed is not warned about: after
`WMO_MIRROR_GONE_STREAK` (3) in a row the mirror is skipped and probed once
per `WMO_HEAVY_INDEX_INTERVAL` (30 min) until it answers again. Three rather
than one because for `cn-cma-xx` the mirror is the fresher feed and one
CloudFront 404 should not cost that. A mirror read alone (pinned, or no
authority resolving) is read every poll and fails as any feed does.
`mirror` / `authority` pin one feed. A changed value is validated on save
(`flows/wmo.py::async_validate_options`, error `authority_feed_unavailable`):
`authority` needs the authority feed to answer, `auto` either feed, under
the config-flow timeout. An unchanged value is not checked, so an entry
whose feed is down can still edit its other options. An absent option means
`auto`. Per-feed failure is tolerated under `auto` (one warning per failure
streak per feed, as ECCC does per NAAD host); only every feed read failing
raises `ProviderError` naming each. The cost of the second feed is one small
GET plus bodies for *new* items only, since `CAPContentCache` keys by URL and
CAP bodies are immutable.

*Resolution* (`wmo.authority_feed_url`, pure over the registry payload,
resolved once per provider instance on first need and retried next poll while
the registry is unreachable): mirror ids and registry ids are not the same
set. A multilingual authority is one record (`th-tmd-th`, `tl-dnmg-en`) whose
`capAlertFeed` lists one URL per language (51 of 140 records do, each with as
many URLs as `byLanguage` entries, paired by index), and the mirror serves
each language under its own id (`th-tmd-en`, `tl-dnmg-pt`). In order: (1) a
bucket folder named like the id, in any record, since the folder names *are*
mirror ids; (2) else the record with that `sourceId`, else the one record
sharing the id's `{country}-{agency}` prefix, two or more being ambiguous;
(3) one URL is the feed; several pick the URL at the index of the `byLanguage`
entry whose primary subtag equals the id's trailing tag, else the first, except
that a record whose URLs are all bucket folders is unresolvable when none
matched in (1): `gw-inm-en` lists `gw-inm-fr` and `gw-inm-pt`, neither its
own, and stays mirror-only, which since the retirement means no feed at
all. `cn-cma-xx`'s record names a different bucket
(`alert-feed-worldweather-org`); a record that names the mirror itself is
read once.

*Body-level filters*: the bucket's `rss.xml` is a lazily-purged recent list
(26 of 120 folders list anything, the largest 50; of 278 bodies read on
2026-10-10, 263 were expired and 17 were `status=Test`), and neither it nor
the national feeds carry `cap:` extensions, so the envelope pre-filter below
cannot run there. `_doc_is_live` drops bodies the status rule refuses (*Message status*) and
expired ones after
parsing on every path, because a first-sight terminal alert fires
`incident_removed` outside boot (`store.py`) and the mirror path never handed
those over. Fail-open on a missing or unparseable `<expires>`.

*Index cost* (issues #304, #309): both index feeds are read with the
validators their last `200` sent (`providers/revalidate.py`: `ETag` →
`If-None-Match`, `Last-Modified` → `If-Modified-Since`), and a `304` replays
the remembered body, so a quiet feed costs one request and no transfer. The
bucket indexes send an `ETag`, the mirror `Last-Modified` only, and both
answer `304` to their validator (measured 2026-10-20). That does not
rescue `cn-cma-xx`, whose record names a ~950 KB, 1000-item index on a bucket
that regenerates between polls: every poll was a full download billed to the
bucket's owner, WMO, about 8 GB a month per install at the default 300 s
interval, and prefix narrowing
does not shrink it because the guid prefilter runs after the download. The
provider measures the authority index on each read, and one over
`WMO_HEAVY_INDEX_BYTES` (256 KB; every other bucket index measured is under
60 KB) is re-read only every `WMO_HEAVY_INDEX_INTERVAL` (30 min), the links of
its last read standing in on the polls between, and on a read that fails,
which is retried next poll, for up to `WMO_HEAVY_INDEX_STAND_IN_LIMIT` (three
intervals) after the last read that succeeded; past that the failure
propagates like any feed failure and the index's alerts go absent as they
did before, so an index that went away for good cannot keep its last list in
sight forever. The mirror, where it still answers, is read every poll
regardless: it is the fresher feed and carries the envelope pre-filter.
Health-gated fallback (mirror alone while healthy) was measured on
`cn-cma-xx` on 2026-10-13 and rejected: the mirror is a fixed
500-item list that is always fresh, and 31% of its items are missing from the
bucket while the bucket carries alerts the mirror evicted, so neither feed
alone is complete and the union stays. The stand-in is what makes the slower
cadence safe: a bucket-only alert stays in sight between reads, so a body
with no `<expires>`, which the store would otherwise end on absence, is not
flapped by the cadence. Diagnostics reports the index's size, link count,
last read and the interval in effect under `source.authority_index`.

*National hosts that fail today* (swept 2026-10-12, 41 records): 7 fail DNS
or TLS, `id-inatews-id` is 403, `sa-ncm-en` is 404, and `ca-msc-xx`,
`is-vedur-is`, `tt-ttms-en` answer something other than XML (a JSON broker,
an API). They resolve and fail the source step with `cannot_connect`. Until
the mirror's retirement they polled the mirror alone under `auto`; since
then they have no feed under any feed source.

**Expiry pre-filter**: the mirror enriched each `<item>` with CAP-namespace
extensions (`cap:expires`, `cap:severity`, `cap:areaDesc`, …).
`_parse_feed_links` parses `cap:expires` (namespace-agnostic) and skips items
already expired, so only currently-active alerts trigger a CAP-body fetch. This
is essential for high-volume sources: PAGASA's mirror feed listed ~500 items,
nearly all expired — fetching every CAP file would blow the coordinator's
per-poll timeout and mark the whole entry unavailable, whereas the ~9 live
items fetch in seconds. Items without a parseable `cap:expires` are kept
(fail-open), so feeds lacking the extension behave as before; the CAP body's
own `<expires>` remains the final authority via normalization. Buddhist-Era
years in the RFC-2822 `cap:expires` (Thai TMD feeds) are corrected to Gregorian
before the comparison — sharing the `MIN_BUDDHIST_ERA_YEAR` threshold with the
body-level `_gregorian` — so genuinely-expired Thai alerts are pre-dropped
instead of read as ~543 years in the future. Since the retirement the
extensions come from the two surviving mirror feeds only: no authority feed
measured carries them (PAGASA's own, read on 2026-10-26, is Atom with 51
entries and no `cap:expires`), so elsewhere every listed item costs a body
fetch on a cold cache and the body-level filter above does the work.

**Mirror lag** (issue #210, history): measured 2026-09-19 to 2026-10-07, and
moot since SWIC retired the mirror's feeds on 2026-10-08 (#333). Nothing below
is live or reported upstream any more; the measurements stay as the record of
why `auto` became a union. The mirror was a copy, and it could stop following a
source without any signal in the feed itself. Three DNMG (Timor-Leste) alerts
issued over 2024-2025 exist in the authority's own feed and never reached the
mirror, whose newest `tl-dnmg-en` item is from December 2023; to a user of that
source an empty feed looks exactly like no warnings in force. The bodies are
byte-identical to the mirror's, so an alert's identity survives either path. A
lagging mirror is indistinguishable from a quiet authority inside one poll,
which is why the `auto` feed source above polls both rather than detecting
anything. The scheduled probe measured it until the retirement
(`docs/provider-watch.md`, *WMO mirror retirement*), filing only while the
authority was still publishing. Mirrors known to lag on 2026-09-19, with the
date of their newest item: `tl-dnmg-en` (2023-12-20), `tl-dnmg-pt`
(2023-09-21), `tl-dnmg-tet` (2022-11-10), `ci-sodexam-fr` (2024-10-04),
`om-met-ar` (2023-10-24), `cg-anac-en` (2024-11-08), `ls-lms-st` (2025-05-21),
`eg-ema-en` (2026-08-01), and five that have never carried an item their
authority published: `af-andma-en`, `ao-inamet-pt`, `cf-dmn-fr`, `gw-inm-fr`,
`sr-meteo-en`/`-nl`. Cameroon's `cm-meteo-fr` joined the list on 2026-09-29
with a different shape: the mirror never stopped, it dropped files. 37 of the
107 alerts the bucket has held since 2022-12 are absent from the mirror,
including the two newest, one of them a storm warning in force at the time. The
probe only paged a lossy mirror while its newest skip was also the bucket's
newest settled file, so the token read as a stall (`cm-meteo-fr@2026-09-15`)
and a later skip filed again under a new date. Senegal's `sn-anacim-fr`
(2026-05-16) followed on 2026-10-01: its first alert in four months, an Extreme
rain warning in force 09-24 to 09-27, never reached the mirror. India's
`in-imd-en` (2026-09-23) filed on 2026-10-04 and was lossy like Cameroon's: 13
of the 59 Actual alerts IMD has uploaded since 2025-09 are absent from the
mirror, two of September's nine among them, each a Severe heavy-rainfall
warning that was in force for a day. Nigeria's `ng-nimet-en` (2026-09-27) filed
on 2026-10-06 and was the lossiest: of the 208 Actual alerts NiMet has uploaded
since May 2024, the oldest month the mirror still listed, 95 are absent, 8 of
September 2026's 18 and both of October's by then among them, each a Severe
thunderstorm warning in force into that night. The files it did carry arrived
in about six minutes.

**Shared CAP parsing**: the CAP body parsing lives in the provider-neutral
`providers/cap.py` module, used verbatim by both WMO and ECCC. `parse_cap_alert`
is namespace-agnostic (handles the `urn:oasis:names:tc:emergency:cap:1.2`
namespace), and the `CAPDoc` / `CAPInfoDoc` containers and `resolve_chain_leaves`
revision logic are imported from there — `cap.py` depends on nothing else in the
package, so providers import the parser, never each other. This keeps `wmo.py`
thin without duplicating ~150 lines of well-understood parsing. WMO builds its
own `CAPAlert` (`provider="wmo"`) rather than reusing ECCC's, since ECCC's
event-name recovery is specific to its bilingual colour-warning headlines.

**Lifecycle**: same revision-chain resolution as ECCC. Within a poll,
`resolve_chain_leaves` (shared `cap.py`) drops superseded revisions (whose
`<identifier>` appears in another alert's `<references>`); only the leaf revision
is exposed.

**Location matching** (mutually exclusive, picked in the config flow):
- **Country-wide** — return every alert published by the source.
- **GPS polygon / GPS tracker** — parses each alert's CAP `<polygon>` into a
  GeoJSON ring and keeps alerts whose ring contains the configured point (static
  coordinates, or a `device_tracker` resolved per poll by the coordinator). Fails
  loud with `ProviderError` when the feed has alerts but none carry polygons (the
  source does not publish per-alert geometry); matches the ECCC/MeteoAlarm
  GPS-mode contract.

WMO CAP has no standardized sub-country region code, so there is no *mode* keyed
on area codes. Sources that publish neither geometry nor a known region scheme —
`cn-cma-xx` is the confirmed case — are narrowed instead by the provider-neutral
`geocode_prefixes` option, which layers on top of any of the modes above (see
*Area geocodes → Geocode-prefix filter*).

**Language**: SWIC bodies are frequently multilingual and document order is not
language order — of the 110 sources sampled on 2026-08-03, 46 carried more than
one `<info>` block and 25 of those led with a non-English one. The source-ID's
trailing segment is *not* a language: `at-zamg-en` leads with `de-DE`,
`ch-meteoswiss-de` leads with `en`, 17 IDs end in `-xx`, one ends in `-marine`,
and 15 of the 110 disagree with their body's first block. `select_info`
therefore matches the `language` option (or `hass.config.language`, passed
verbatim so `en-GB`/`en-US` and `pt-PT`/`pt-BR` stay distinct) against each
block's `<language>`: casefolded exact, then BCP 47 primary subtag, then any
English block, then document order. The English step is what makes the fallback
predictable when a document lacks the preferred language; ECCC deliberately has
no such step, since a French Canadian must not silently receive English. The
alternate that populates the `*_alt` fields is chosen by the rule shared with
MeteoAlarm (`cap.alternate_info_index`, issue #154): an English block in
another language, else the first other-language block, so `mo-smg-xx`
(`zh-mo`/`pt-PT`/`en-US`) gives a Chinese reader English rather than
Portuguese. Duplicate tags resolve first-match-wins, which is why a source
emitting one `<info>` per *area group* (`ca-aema-xx`) still surfaces only its
first group — the pre-existing limitation ECCC #45 covers, not a language
concern. All three multi-language providers now select a block; their ladders
differ by design and stay per provider.

**Severity**: standard CAP `<severity>` passthrough — WMO has no dedicated
branch in `_normalize_severity`, so it falls through to the generic non-NWS
path (lowercase the CAP value, clamp off-axis values to `unknown`).

**Concurrency**: CAP XML is fetched with `asyncio.Semaphore(5)` and the shared
`CAPContentCache`; parsing is offloaded to `loop.run_in_executor`. CAP fetch
failures are skipped gracefully (the alert is dropped for that poll), not
surfaced as metadata-only entries.

**Identity**: `sha256(identifier)[:12]`. WMO CAP identifiers are sender-scoped
and stable across `Update`/`Cancel` re-issues for one logical event. Falls back
to hashing the CAP URL when the identifier is missing.

**Field mapping**:

| CAP field | CAPAlert field |
|---|---|
| `<identifier>` | `identifier`, primary source for `id` |
| `<sender>` | `sender` |
| `<sent>` | `sent` |
| `<status>` / `<msgType>` / `<scope>` | same-named fields |
| `<references>` (flattened to identifier strings) | `references` |
| `<info>/<language>` | `language` |
| `<info>/<category>` | `category` |
| `<info>/<event>` (fallback `<headline>`) | `event` |
| `<info>/<urgency>` / `<severity>` / `<certainty>` | same-named fields |
| `<info>/<responseType>` | `response_type` |
| `<info>/<effective>` / `<onset>` / `<expires>` | same-named fields |
| `<info>/<senderName>` | `sender_name` |
| `<info>/<headline>` / `<description>` / `<instruction>` / `<web>` | same-named fields |
| `<info>/<area>/<areaDesc>` | `area_desc` |
| `<info>/<area>/<polygon>` | `geometry` (GeoJSON Polygon or MultiPolygon) |
| `<info>/<eventCode>` + `<parameter>` blocks merged | `parameters` (parameters win on collision) |
| `<info>/<area>/<geocode>` (all schemes, keyed by `valueName`) | `geocodes` — see *Area geocodes*. WMO's sources are heterogeneous, so non-`SAME` schemes are surfaced rather than dropped |
| RSS `<item>/<link>` (CAP XML URL) | `url`, identifier-fallback source for `id` |
| `sha256(identifier)[:12]` (or `sha256(url)[:12]` fallback) | `id` |

### Calendar correction (Buddhist-Era years)

Thailand's TMD, surfaced via SWIC, emits Buddhist-Era years (Gregorian + 543) in CAP dateTime fields, e.g. `2568-08-05T22:50:00+07:00`. Left uncorrected, `_compute_phase` never expires the alert and the card renders nonsense ("STARTS IN 198034d"). The WMO provider rewrites **only the year** as it builds the alert (`providers/wmo.py::_gregorian`) when it is at or above `MIN_BUDDHIST_ERA_YEAR` (2400) — the Thai solar calendar is Gregorian apart from the era number, so month, day, time, and UTC offset are preserved verbatim. Detection is value-based: no Gregorian weather alert carries a year near 2400, while every BE year is 2543+, so the threshold cannot mangle a valid timestamp. The same threshold corrects the RFC-2822 `cap:expires` in the RSS envelope (`_gregorian_year`), which the pre-filter reads before any body is built. The fix is WMO's because TMD is the one source that publishes BE years and SWIC is the one path it reaches this integration by; normalization downstream sees Gregorian dates only (issue #216 moved it out of `normalize.py`).

---

## BBK / NINA — CAP-over-JSON mapping (issue #66)

**API**: `https://warnung.bund.de/api31`, public, unauthenticated. The
`nina.api.proxy.bund.dev` mirror did not answer during probing; the origin
does. Three endpoints, all keyed by the warning id the API mints:

| Endpoint | Role | Notes |
| :-- | :-- | :-- |
| `dashboard/{ars}.json` | district index | `ars` is the 12-digit Amtlicher Regionalschlüssel at **Kreis** level: first five digits, zero-padded. Municipality codes 404 (`010510011011` vs its district `010510000000`, probed 2026-09-19), unknown codes 404, malformed 400 |
| `{channel}/mapData.json` | national index per channel | `mowas` / `katwarn` / `biwapp` / `lhp` / `dwd`; GPS scopes union all five |
| `warnings/{id}.json` | the CAP document | CAP 1.2 with JSON keys; a superseded `dwd.` id 302s to an archive URL, which aiohttp follows |
| `warnings/{id}.geojson` | the polygons | `FeatureCollection` of `[lon, lat]` `Polygon`s with styling props; `area[]` in the document carries only `areaDesc` |

**Scopes.** District (typed ARS, stored under `zone_id`, validated live: the
dashboard's 404 becomes `unknown_bbk_region`), GPS coordinates and GPS
tracker. There is no national mode and, per the issue discussion, **no channel
selector and no severity option**: the civil-protection channels are the reason
the provider exists, and the DWD channel is the same Warnstufe 3–5 warnings
MeteoAlarm Germany relays. The ARS is typed rather than picked because the
official municipality registry is 11,284 rows and 430 KB (6 s to fetch on
2026-09-19), and the dashboard only answers at district level anyway; a
municipality code is widened to its district, as the NINA app does.

**Parsing.** `cap.cap_doc_from_json` reads the document into the same `CAPDoc`
the XML parser produces — `category` and `responseType` arrive as lists,
`eventCode` / `parameter` / `geocode` as `{valueName, value}` pairs,
`references` as the usual comma triples — so language selection
(`cap.select_info`, shared with WMO), `resolve_chain_leaves` and the alert
builder are all shared code. Field mapping is the WMO one; additions:

| `CAPAlert` field | Source |
| :-- | :-- |
| `id` | `sha256(identifier)[:12]`, one per revision (see identity below) |
| `sender_name` | `info.senderName`, else the `sender_langname` parameter (MoWaS names the authority there and leaves `senderName` empty; `sender` is a station code like `DE-SL-SLS-W038`) |
| `parameters` | eventCodes + parameters + `bbk_channel` (`dwd` / `mowas` / `katwarn` / `biwapp` / `lhp`, from the id prefix; `dwdmap.` and `dwd.` are both DWD) |
| `geometry` | the `.geojson` polygons; `None` when that fetch fails, and the alert still ships |
| `geocodes` | empty in practice; the convention row declares `publishes_geocodes=False` so the prefix filter is withheld |

**Languages.** `info[]` carries 8–9 blocks: DWD tags them `de-DE` / `en` /
`ar` / `es` / `fr` / `pl` / `ru` / `tr`, MoWaS `de` / `de-LS` / `en` / … with
case differing between channels. `de-LS` is *Leichte Sprache*, the easy-read
register, and is offered as its own option. `select_info` therefore takes an
exact casefolded match anywhere in the document before a primary-subtag match
(MoWaS leads with `de`, so a one-pass matcher would never reach `de-LS`), and
a `de-LS` preference on a DWD document degrades to `de-DE` by subtag. `auto`
passes `hass.config.language` through; a language the document lacks falls
back to English, then to the first block.

**Identity and lifecycle.** Every revision is a new document naming its
predecessor in `references` — MoWaS re-dates the id
(`mow.DE-SL-SLS-W038-20260904-000` → `…-20260901-000`), DWD mints a fresh
epoch and uuid — and the predecessor leaves the index (and usually the host:
the DWD predecessor 404'd) when the successor is listed. The id is therefore
per revision, like ECCC's and WMO's, and the store's `references`-aware
supersession turns the hop into `incident_updated`; `resolve_chain_leaves`
still runs within a poll as insurance. MoWaS documents publish **no
`expires`** (and no `onset`), so under the default absence policy they end
when the index withdraws them, which is the feed's contract. DWD documents
carry `expires` and are retained until it when the index blinks. A MoWaS
warning has nothing to hold it, so in GPS and tracker scopes a channel index
that fails is stood in for by its last good read, for up to
`BBK_INDEX_STAND_IN_LIMIT` (90 minutes, #453). Before that, one failed index
read as the channel's warnings withdrawn: they ended and were created again
when it answered. The stood-in rows go through the same document fetch, so a
warning withdrawn during the outage still ends on its redirect; a warning
first listed during it waits for the index. A district scope reads one
dashboard URL and fails the poll instead.

**Withdrawal before the index catches up.** A withdrawn MoWaS warning stays
listed for hours while its document URL 302s into `archive/` (#295), so the
document fetch refuses redirects and drops one into the archive. That flip
happens under a URL the shared cache already holds, so documents are fetched
with `revalidate=True`: each poll sends the stored `ETag`, a live document
answers `304` with no body, and a withdrawn one still answers the redirect
(8 live and 4 withdrawn ids, 2026-11-02). A failed revalidation serves the
cached body rather than end a live warning on a dropped request. Geometry is
fetched only for documents that pass, so it stays a plain cache hit.

**Pre-fetch filtering.** Dashboard rows carry `expires` and DWD mapData rows
`expiresDate`; rows already past are dropped before any document is fetched
(fail-open on an unparseable value). The civil-protection channels publish no
expiry on the index, so every row of theirs is fetched.

**Icons.** DWD's `GROUP` eventCode (`WIND`, `THUNDERSTORM`, `HEAT`, …) is the
classifier for the weather channel — `event` is German prose and even the
English block's "storm-force gusts" matches no weather needle. The
civil-protection channels leave `event` generic (`Gefahreninformation` in
every language) and put the hazard in a catalogue-translated headline
("Contaminated drinking water", "Fumes"), so a BBK needle table runs over the
English event *and headline*, then falls through to the international
substring tables.

**Deferred.** Last-good-shape retention (the GDACS #203 pattern) — not
observed as needed against warnung.bund.de; a district-name lookup for the
ARS field; a direct `opendata.dwd.de` provider (the entry above).

---

## Australia — EDXL-wrapped CAP-AU state feeds (issue #127)

Every Australian state runs its own agency and its own feed; there is no
national aggregator. Four publish the same profile, an EDXL-DE
`EDXLDistribution` envelope carrying one CAP-AU 1.0 `<alert>` per
`contentObject`, so they share one provider and one entry per state (all four
profiled 2026-09-19):

| State | Agency | Feed | Notes |
| :-- | :-- | :-- | :-- |
| NSW | NSW Rural Fire Service | `rfs.nsw.gov.au/feeds/majorIncidentsCAP.xml` | 556 KB / 99 alerts; default-namespace CAP; `<incidents>`; HTML in `description` |
| QLD | Queensland Fire Department | S3 `bushfireAlert_capau.xml` | `cap:`-prefixed; 0.5 km marker circles; two id families: `QF7-26-110229` incident numbers (stable, the 2026-09-19 capture's were still live on 2026-09-22) and `WARN-n` warnings (a message counter that re-mints on most updates, no `<references>`); `Location` parameter equals `areaDesc` on every alert |
| WA | DFES Emergency WA | `api.emergency.wa.gov.au/v1/capau` | `cap:`-prefixed; 403 on HEAD and every other path; no `AlertLevel` parameter; `expires == sent`; a malformed `eventCode` (its `valueName` sits outside it) the parser drops |
| TAS | TasALERT (TFS + SES) | `alert.tas.gov.au/data/cap-au.xml` | multi-hazard (SES storm advice); `<incidents>` with an agency prefix; a real 10 km circle alongside polygons |

Victoria's OSOM feed is GeoJSON with an embedded `cap` object, not CAP
transport, and belongs to a provider of its own; SA, NT and ACT publish no CAP.

**Scope.** A state, picked from a closed dropdown and stored under
`province`, the sub-national key ECCC already uses, so the scope key, the
entry title (`CAP Alerts AU (NSW)`) and diagnostics need no new case. Scope
validation returns `None`: there is nothing upstream to ask. **No GPS or
tracker mode**: a point can only be tested against polygons, and 44/99 NSW
and 53/73 QLD alerts carry a location marker and no polygon, so a GPS scope
would silently drop most of a feed, the inconsistency #27 warned about. The
card's radius filter over `points` is the intended consumer.

**Parsing.** The envelope is the only new parsing and it lives in the
provider, as ECCC's Atom and WMO's RSS do: every element in the CAP 1.2
namespace named `alert` is handed to `cap.cap_doc_from_element`, which reads
the namespace off the element's own tag and so takes the `cap:`-prefixed and
default-namespace variants identically. `CAPDoc` gained `incidents` (CAP 1.2
§3.2.1) for this provider's identity. Field mapping is the WMO one; the
differences:

| `CAPAlert` field | Source |
| :-- | :-- |
| `id` | `sha256("{state}:{incidents}:{eventCode}")[:12]` where the feed publishes `<incidents>`; `sha256("{state}:{areaDesc}:{eventCode}")` for a QLD `WARN-n` warning; else `sha256("{state}:{identifier}")`. NSW and TAS re-mint `identifier` on every update (NSW writes `{sent}:{incident}`, TAS a global counter) and keep `<incidents>` constant; TAS also publishes more than one product per incident (a Bushfire Advice and a Smoke Alert for one fire, #218), which the govshare `eventCode` separates. QLD publishes no `<incidents>` and re-mints `WARN-n` on most updates with nothing on the wire naming the predecessor (#116: 36 re-mints across 74 ids in 46 hours, sampled 2026-09-20 to 09-22); one fire can carry two warnings at once, each for its own street set at its own tier (Teelah, 2026-09-22), so the area description is the key: it separates concurrent warnings and survives a re-issue, and a tier change on one area updates the entity rather than replacing it. QLD `QF…` incident numbers and WA use the identifier; whether WA re-mints is unsampled |
| `expires` | **never carried.** NSW and TAS stamp the envelope's `dateTimeSent` + 24 h on every alert (receding every poll), QLD `sent` + 24 h, WA `sent` itself, which `normalize` would read as already expired. A regeneration TTL, not an end time |
| `parameters` | every non-empty CAP parameter; on WA, `AlertLevel` is filled in from the headline so the attribute surface is uniform |
| `description`, `instruction` | flattened from the HTML NSW and QLD embed (`<br />` → newline, tags dropped, entities unescaped); the dropped anchor targets are the `web` URL |
| `geometry` | the fire-ground polygon(s) where published; else the marker point |
| `points` | circles up to `AU_POINT_RADIUS_KM` (0.5): NSW `0`, WA `0.0`, QLD `0.5`. TAS's 10 km circle is an area and stays out |
| `geocodes` | one constant ISO 3166-2 code per feed (`AU-NSW`); the convention row declares `publishes_geocodes=False` so prefix narrowing is withheld |
| `status` | verbatim. NSW, QLD and WA are screened by the shared status rule (*Message status*). **TAS is not**: TasALERT stamps `Test` on real public products. Both Smoke Alerts on record carry it (Glenfern, Wayback snapshot 2024-08-15; Dodges Ferry, 2026-09-20, sharing its `<incidents>` with an `Actual` Bushfire Advice for the same fire), each with a public alert.tas.gov.au page and no test wording, as did a police shark sighting (#238). Its ladder products (Bushfire Advice, SES Flood Advice) are `Actual`. `_STATUS_UNRELIABLE_STATES` keeps every TAS message |

**Severity** is the Australian Warning System tier, read by the `au`
convention row (`au_alert_level_severity`): Emergency Warning → `extreme`,
Watch and Act → `severe`, Advice → `moderate`, and the agencies' own tiers
below the ladder (QLD `Information` and `Notification`, the latter on smoke
notices, NSW `Not Applicable` and `Planned Burn`) → `minor`. CAP `<severity>` is uniform or near-uniform on every feed (QLD:
68 `Minor` and 5 `Moderate` across two tiers; NSW's planned burns say
`Unknown`), so it is the fallback, not the source. WA's tier comes from the
headline prefix ("Bushfire Advice MONITOR CONDITIONS - …"). No Watch and Act
or Emergency Warning was live when profiled (pre-season); the ladder is the
national standard every state agency publishes under.

**Lifecycle.** With no expiry, no terminal vocabulary and no termination
lookup, `store._retain_on_absence` ends an alert the moment its feed
withdraws it, the GDACS arrangement, and the contract of a "current
incidents" feed (WA sets RSS `ttl` 1; NSW regenerates every minute or two).
That is also why a non-200 or unparseable body raises `ProviderError` rather
than returning `[]`: under this rule an empty result says every incident
ended. QLD does mint a new `WARN-n` for most updates of one fire (the
sampler behind #116 saw Teelah run through twelve ids in two days), which
is why its warnings are keyed on the area description above; on the
identifier every update would have ended one entity and created another.

**Options.** The shared polling fields plus a minimum alert level (`All`
default, `Advice`, `Watch and Act`, `Emergency Warning`) on `alert_level`, the
key GDACS uses. Applied in the provider after parsing on the same tier
derivation the severity hook uses, so the floor and the entity state cannot
disagree. That holds for an alert with no tier at all, too: it ranks by its CAP
severity read back onto the ladder (`extreme` with Emergency Warning, `severe`
with Watch and Act, `moderate` with Advice), the same fallback its entity's
severity takes. The case is DFES's hazmat warnings (#242), published off the
ladder as `Extreme` and shelter-indoors in content; every other tierless
record on the live feeds was `Minor` when checked (2026-10-03). An
informational tier ranks below Advice whatever its CAP severity. `All` is the
default because a state feed is not a global one and a
planned burn is something a user in that state may want on the map; NSW is 99
entities under `All` and 40 under `Advice`. No language option (single
language), no marine toggle, no geocode prefix field.

**Icons.** A needle sweep over the event text plus the `IncidentType`
parameter (fire / storm / flood / tsunami / cyclone / heat / smoke / hazmat /
closure / rescue), then the international tables. The govshare `eventCode`
would classify three feeds but WA's is malformed, so text is the one
classifier that reaches all four.

**Deferred.** Conditional GET: three of the four hosts publish an ETag (WA
rejects HEAD), but ECCC's implementation is host-specific; aiohttp negotiates
gzip meanwhile, which takes NSW to 65 KB on the wire. Victoria (GeoJSON
transport). A WMO-style per-state name lookup is unnecessary with four
states.

## GeoSphere Austria — Warn API mapping (issue #300)

GeoSphere (the former ZAMG) issues the meteorologists' warnings per
municipality. MeteoAlarm relays them at district level with the text
compressed; this reads them one level finer. The two identifier sets are
disjoint (MeteoAlarm's is a timestamp plus a district code, with no
`warnid` anywhere), so an entry here next to a MeteoAlarm Austria entry
shows every warning twice. The docs say pick one.

**Transport.** One `getWarningsForCoords?lon&lat&lang` per entry per poll,
coordinates rounded to four places. The answer is a GeoJSON Feature: the
municipality's MultiPolygon, its number (`gemeindenr`) and name, and every
warning on it with full text. The national `getWarnstatus` index is not
used: it carries no text, and its HEAD `Last-Modified` is the time of the
request, not of the data (two HEADs a second apart, 2026-10-27), so it is no
change token. Outside Austria the endpoint answers 404, which is both the
flow's scope check and, for a tracker that left the country, a
`ProviderError`: an empty list would read as all clear for a place the
source does not cover.

| Field | CAPAlert |
| :-- | :-- |
| `warnid` | `id` = `sha256("geosphere:{warnid}")[:12]` |
| `chgid` | `msg_type` Update when > 1, else Alert; in `identifier` and `parameters` |
| `warntypid` (1–7) | `event` per language (`Windwarnung` / `Wind warning` …); the icon hook |
| `warnstufeid` (1–3) | `severity` Moderate / Severe / Extreme |
| `rawinfo.start` / `end` | `onset`, `effective` / `expires` (UTC epoch) |
| `begin` / `end` | fallback only, Vienna local, dotted or ISO |
| `create` | `sent` |
| `text` | `headline` |
| `auswirkungen`, `meteotext` | `description`, impacts first |
| `empfehlungen` | `instruction`, None when empty |
| `gemeindenr`, `name` | `geocodes` `{"GKZ": …}`, `area_desc` |

**Identity is the warning id alone.** Entity unique ids are already
namespaced by entry, so the municipality adds nothing, and it would re-mint
the entity when a tracker crosses a boundary under the same warning.
`verlaufid` ("the warning's manifestation") stays out until a live sample
says what a new one means; erring that way keeps one entity.

**Geometry.** EPSG:31287 metres, reprojected by `providers/austria_lambert`:
the Lambert Conformal Conic 2SP inverse on Bessel 1841 (exact against pyproj)
then the EPSG:1618 Helmert to WGS84 (0.74 m worst case over Austria, 121 m
without it; `scripts/geosphere_projection_probe.py`). The published nesting
is kept, so an enclave's hole stays a hole, which `geometry_from_polygons`
would flatten into a second polygon. `web` and `url` are GeoSphere's warning
map framed on the municipality's native bbox, never the request URL, which
carries the entry's coordinates.

**Lifecycle.** Default retain policy. Every warning has an end time, so
time retires it. Whether a cancelled warning vanishes from the response or
comes back with a shorter end was not observable when this shipped (no
warnings anywhere in Austria on 2026-10-27).

**Options.** Language `de` (default, the source text) or `en`, sent as
`lang`; no second-language fetch. Geocode-prefix narrowing is offered: the
municipality number's leading digit is the Bundesland, which means something
for a tracker entry. No marine toggle.

---

## U.S. Tsunami Warning Centers — product slots (issue #298)

NTWC (Palmer, `PAAQ`) and PTWC (Honolulu, `PHEB`) publish no feed. The
documented `events/xml/{PAAQ,PHEB}CAP.xml` and Atom files hold one message
each, the center's latest across every product, so an aftershock statement
replaces a running warning sequence there. The undocumented per-product slot
is what works: `events/json/{TWCID}{WMOID}.json` holds the product's latest
bulletin, and its `eventDir` plus `{TWCID}CAP.xml` is that bulletin's CAP.
NWS carries the Warning, Advisory and Watch for U.S. zones, but no
information statements, nothing for BC, and nothing international.

**Scope is a domestic region**, stored under `CONF_PROVINCE` like the AU
state, and each region is two slots (`const.TWC_REGIONS`):

| Region | Warnings | Information |
| :-- | :-- | :-- |
| `AK` Alaska, BC, U.S. West Coast | PAAQWEAK51 | PAAQWEAK53 |
| `EC` U.S. East and Gulf coasts | PAAQWEXX30 (never issued, assumed) | PAAQWEXX32 |
| `HI` Hawaii | PHEBWEHW40 | PHEBWEHW42 |
| `GU` Guam, Northern Marianas | PHEBWEGM40 | PHEBWEGM42 |
| `AS` American Samoa | PHEBWEZS40 | PHEBWEZS42 |
| `PR` Puerto Rico, USVI | PHEBWECA40 | PHEBWECA42 |

Slots can't be enumerated: a product's slot 404s until it is first issued, so
the table came from brute-forcing the `WE{region}{nn}` space
(`scripts/twc_slot_probe.py --discover`, 2026-10-27). A 404 reads as an empty
slot. A slot keeps its last bulletin forever (PAAQWEAK51 still held a
2025-09-18 cancellation), so liveness comes from the bulletin, never from the
slot. PHEBWEHW42 is not valid JSON (`"eventLat" : 28.,`); `eventDir` is read
with a pattern.

**Transport.** Each slot through `revalidate.FeedValidators`: tsunami.gov
answers `If-Modified-Since` with `304`, which matters because the AK slot is
125 KB (8 KB gzipped) of tide-gauge observations. The CAP body is fetched
only when `eventDir` moves, and memoized per slot on the provider, since a
bulletin never changes at its own URL. A failed slot fails the poll; a failed
bulletin skips its slot for the cycle and the store retains what it held.

| Bulletin | CAPAlert |
| :-- | :-- |
| slot + `<incidents>` | `id` = `sha256("{slot}:{incidents}")[:12]` |
| `<identifier>`, `<references>` | qualified with the product: `PHEB-1-26297050/WEHW42` |
| `<event>` | `event`: Tsunami Warning / Advisory / Watch / Information / Cancellation |
| `<severity>` etc. | as published: Advisory and Watch are Moderate, statements Minor |
| `<expires>` | `expires`, 1 to 2.5 h after `sent` |
| UGC `<geocode>` | `geocodes` (warning bulletins only) |
| `<parameter>` | `parameters` verbatim: VTEC, `EventLatLon`, `EventPreliminaryMagnitude`, … |
| `<area>` circle | not drawn (below) |

**Identity is the product plus the incident.** `<incidents>` is the event id
and holds across a product's bulletins (Watch → Advisory → Cancellation is
one entity). It does not separate products: PTWC writes `PHEB-{n}-{eventid}`
as the identifier of every product for one event, and both centers send as
`ntwc@noaa.gov`. On 2026-10-25 HW42, GM42 and ZS42 were three different
statements under `PHEB-1-26297050`, and the PR/USVI cancellation and the
Caribbean international final shared `PHEB-3-26175001`. That breaks CAP's
sender-plus-identifier uniqueness, and the store links revisions by
identifier: one product's `<references>` would supersede another product's
alert, which would then leave with no `incident_removed`. Qualifying both
fields with the product restores uniqueness without reinterpreting anything.

**Lifecycle.** A product ends on `Tsunami Cancellation`, sent as
`msgType=Update` with urgency Past and a VTEC `CAN` action, which
`normalize` alone would read as a live update. The provider writes
`lifecycle_status = "cancelled"` for that event, a `.CAN.` VTEC, or a message
with no `<info>` (how PTWC's international threat sequences end), and the
row maps it to `ended`. Default retain policy: every bulletin carries an
`expires`, so a slot taken over by a second event leaves the first `stale`
for at most 2.5 hours.

**Geometry: none.** Warning bulletins describe the threatened coast in text
and UGC zones and carry no shape. Statements and cancellations carry one
`<circle>`, at the epicenter; drawn as the alert's area it would pin a quake
thousands of kilometres off onto the user's map. It stays in `EventLatLon`.

**Options.** None beyond polling. No language (English only), and no
geocode-prefix field (`publishes_geocodes=False`): statements and
cancellations carry no geocodes, and on a quiet day every slot holds one, so
the coordinator's filter would fail the entry as a source without geocodes.

**Not yet covered.** PTWC's international threat messages (PHEBWEPA40/42 for
the Pacific, PHEBWECA41/43 for the Caribbean) publish no `expires`, Unknown
severity on every field, and country names instead of zones. Retention with
no expiry and a terminal vocabulary never ends, so a threat sequence pushed
out of its slot would stay forever. They need the provider to fetch bulletin
N+1 at the event's directory (`discovers_terminations`), which is its own
change.

---

## Alert Store (`store.py`)

Holds the previous poll's alerts in memory and diffs incoming alerts to detect new / phase-change / removed transitions. Only stateful component between polls — providers and the coordinator remain stateless. It takes no `hass`: events go out through a `fire` callable and entity ids come back through a `lookup_entity_id` callable, both supplied by the coordinator, so the store is bookkeeping over two functions.

### Design notes

- **In-memory, seeded at boot from the registry and the restore file** (issues #250, #350). The store itself persists nothing, so after a restart `_previous` is empty. Two things survive. The entity registry holds the alert ids under the entry's unique_id prefix, exactly the set known before the boot; the coordinator reads them (`known_alert_entities`) and hands them to the store at construction (the sensor platform hydrates the same set when it loads, which at boot is before the first fetch, #404). And `restore.AlertRestoreStore` holds one `.storage/cap_alerts.<entry_id>` file per entry with, per live alert, `store.RECORD_FIELDS`: `identifier`, `sender`, `event`, `area_desc`, `severity_normalized`, `phase`, `expires`. Not the content (RFC §2.5 argues against persisting it; #281 and #289 are the record of that larger option) and not `RestoreEntity` (core holds a removed entity for seven days and rewrites the whole file per dump, `docs/evidence/restoreentity-keeps-a-removed-alert-for-seven-days.md`). The coordinator loads the file before the first refresh (`async_restore`) and `store.restore` seeds `_previous` with those fields (skipping a record with no `identifier`, which only ECCC's pre-#370 metadata-only stand-in ever had), marked `stale`, so the first reconciliation runs the steady-state rules on them: silent while live, `incident_updated` on a kept field that moved (the diff is limited to the kept fields until a live sighting replaces the record), the absence rule when missing, and a removal that carries the real severity and area. The file is written when a reconciliation fired or parked an event (the same transition count the last-updated sensor reads) with a ten-second coalescing delay, and once at unload and at `EVENT_HOMEASSISTANT_STOP` so `confirmed_at` is the last reconciliation; it carries the scope key, so a scope that changed across the restart suspends retention on the first cycle. An id with no record, which is the first boot after the upgrade or a lost file, keeps the registry path: a known id still live fires nothing, an id not in the registry fires `incident_created`, and a known id still absent on the second reconciliation, when the sensor's grace window drops the entity, fires `incident_removed` carrying only what the registry kept, the id and the entity's name: `phase: cancel`, `severity: unknown`, no `area_desc`, no `removal_reason`.
- **Events are lightweight.** Payload contains only the RFC §2.3 schema plus two project extensions (`entry_id`, `area_desc`). Automations that need full details read the entity attributes — avoids duplicating the CAP payload on the bus. See [`events.md`](events.md) for the full schema.
- **Runs after normalization.** `phase` must be set before diffing.
- **Events carry the cycle's context** (issue #310). The `fire` callable the coordinator supplies stamps each event with the `Context` it minted for the reconciliation, the same one the one write Activity shows is made under, the last-updated sensor's, so Activity's "What happened" line can resolve the last-updated change to the event that caused it. Logbook attributes a row to the first row it saw with that context, hidden rows included, and listeners run in no promised order, so a write it hides (the count sensor's, the alert entities'; both are continuous sensors to logbook) takes no context, or it could be the origin a visible row is traced to. The deferred `incident_created` is the exception: it fires after the cycle's writes, so it would otherwise be read as *caused by* one of them, and it goes out under a context of its own, naming the user's context as parent when a refresh button press asked for the cycle. The store knows none of this; `_async_fire_event` on the coordinator decides from whether the cycle's listeners have run. The rows themselves come from `logbook.py`, which describes the three events for the logbook platform. See [`events.md`](events.md#activity-and-the-logbook-issue-310).
- **Filter is internal to `store.process`.** The coordinator hands in the full normalized list (including `cancel`/`expired`). The store fires `incident_removed` with the true terminal phase and then drops those alerts from the returned active set — so the event payload's `phase` distinguishes cancel from expired directly. Alerts that vanish silently between polls are inferred as `expired` when past their `expires` timestamp, otherwise `cancel`.
- **Tombstones make an ending announced-once** (issue #145). Dropping a terminal alert from the active set also drops it from `_previous`, so the next reconciliation reads a record the source is still publishing as a first sighting that is already terminal — and re-announces the ending, once per cycle, for as long as it is published (48 h on ECCC, and ~60× an hour of that under streaming, where every heartbeat rebuilds the active set). `_tombstones` is the memory `_previous` cannot carry: an id announced as removed suppresses the next terminal sighting instead of firing. Any non-terminal sighting clears it, so a reissue still fires `incident_created`. Ageing is *idle* — each suppression restamps the entry — which makes the TTL a bound on absence-and-return rather than on a source's retention window, and sizes it from measurement: the NAAD host-gap probe has records dropping out of `rss.alertready.ca` and coming back up to ~21 h later, ended alerts among them, so `TOMBSTONE_IDLE_TTL` is 48 h. Erring long costs nothing measurable (ids are OID- or hash-derived and never recycled onto another incident); erring short is the bug.
- **The tombstone also follows the CAP identifier, not just the id** (issue #185). `_tombstones` alone only recognises the *same* revision reappearing; it misses a source re-issuing an already-ended record under a new revision, since `sent` is a key input and the new bilingual key has no tombstone of its own. `_tombstoned_identifiers` closes that gap: a terminal alert whose `references` name a CAP `<identifier>` already recorded there is the same ending under a new key, suppressed the same way and folded into both maps so a further revision is caught too. Streaming is where this bites — polling collapses same-cycle revisions before the store sees more than one — so the regression tests feed the store one revision per call. A lineage going live again pops its referenced identifiers back out, so a later, genuine ending of that lineage isn't swallowed as a duplicate of the one the revival superseded.

---

## Config Flow

Split into two concerns, both wired in `config_flow.py`, which composes one
mixin per provider out of `flows/` (Home Assistant registers one flow class per
domain, and hassfest requires it to live in a file named `config_flow.py`):

- **Reconfigure flow** — identity (provider, zone / GPS / tracker / province / country / regions / area-code prefixes). Shows the same top-level provider menu as initial setup, so NWS / ECCC / MeteoAlarm switches work without remove/re-add.
- **Options flow** — behavior (scan interval, timeout, language, area-code prefixes). Applied live: updates `coordinator.update_interval` and timeout in place and calls `async_request_refresh()`. No reload, no coordinator teardown.

### GPS prefill (issue #128)

Every GPS-coordinate step defaults to Home Assistant's own home location, via
`flows/common.py::_home_gps` fed into the shared `_gps_schema`. Setup steps get
the home; reconfigure steps get the stored point and fall back to the home only
when there is none, which is the mode-switch case (an NWS zone entry or a
global GDACS entry moving to GPS mode).

**A home can be unset two ways**, and only one is falsy. `core_config.py`
initializes both coordinates to `0`, while the onboarding map centers on
Amsterdam when the user skips the location step — so a bare truthiness check
prefills coordinates nobody chose. Both are rejected; core's `met` integration
guards on the same pair. `_home_gps` returns `None` rather than `""` in that
case, so the field renders exactly as it did before the feature existed.

The prefilled string is the format `_validate_gps` emits, so a value accepted
unchanged round-trips to itself and keys the same scope as one typed by hand.

Deliberately not a `LocationSelector`: it returns a dict with a radius rather
than the `"lat,lon"` string every provider's GPS mode consumes, which would
reach `_validate_gps`, `_compute_device_title` and `providers/gps.py` for what
is fundamentally a prefill.

### One entry per scope (issue #130)

Each entry's `unique_id` is a **canonical scope key** built from entry data by `flows/common.py::compute_scope_key`:

```
nws:zone:OHC035,OHC049
nws:gps:39.7392,-104.9903
eccc:province:AB
wmo:source:mx-smn-es:gps:1.0,2.0
meteoalarm:country:FR:regions:FR001,FR002
gdacs:global
```

Two entries on the same scope would poll the same feed twice, register two devices, and mint two alert entities per alert. Nothing prevented it before: eighteen create paths called `async_create_entry` directly, and `async_set_unique_id` appeared nowhere in the integration.

**Every present component participates**, rather than the first one matching. A WMO entry is a source *and* a location; a MeteoAlarm entry a country *and* a region set. Collapsing either would call two genuinely different entries the same.

**Canonicalization is the actual work.** The same scope can be typed several ways, so multi-value fields are sorted (`OHC049,OHZ035` and `OHZ035,OHC049` are one scope) and single-value fields arrive pre-normalized from their validators — `_validate_gps` round-trips through `float`, `_validate_zone` upper-cases.

**Options are not identity.** Polling interval, language, marine exclusion and geocode prefixes all change after creation without changing which feed and area the entry watches, so none of them enters the key. (The issue lists prefixes among the fields to sort; that predates their move out of entry data.)

The guard is enforced in one place rather than eighteen. `ScopedEntryFlowMixin` — which every provider mixin now derives from instead of `ConfigFlow` — exposes `_async_create_scoped_entry` and `_async_update_scoped_entry`, and the steps call those instead of `async_create_entry` / `async_update_and_abort`. Reconfigure needs its own check: it is *expected* to change the key, so `_abort_if_unique_id_configured` would match the entry against itself and refuse every no-op edit; the mixin instead aborts only when a **different** entry already holds the key.

The duplicate check does **not** read unique IDs. `_abort_if_scope_configured` recomputes the scope from every existing entry's data, because an entry can legitimately carry no unique ID: the backfill below skips one whose key another entry already holds, and only retries at the next setup. Delete the holder and, on a unique-ID comparison, the twin is invisible — a duplicate walks straight through. That was found on the dev instance within an hour of the feature landing, by deleting one of a duplicate pair and re-adding it.

Entries created before this landed have no `unique_id`, so `__init__.py::_async_ensure_scope_key` backfills one at setup — without it the guard would protect new installs only. A key another entry already holds is left unset and warned about instead of forced: Home Assistant logs an error and re-indexes on a duplicate, and a pair of pre-existing duplicates is precisely what nothing here can safely merge on the user's behalf.

### Validating a scope before the entry exists (issue #131)

The flow used to check syntax and stop there. `OHZ999` matches `_ZONE_RE` and does not exist, so it created an entry that set up cleanly, polled forever and never produced an alert — with no signal that anything was wrong.

`AlertProvider.async_validate_config` answers whether a scope *resolves*, returning a `strings.json` error key or `None`. Not whether the service is up: "is api.weather.gov reachable" is the coordinator's problem and already surfaces as an unavailable entity.

| Provider | Check | Cost |
| :-- | :-- | :-- |
| NWS | `/zones?id=A,B` returns a feature per zone it knows | one request for the whole list |
| ECCC | province is in the SGC table | none — the feed is national |
| MeteoAlarm | the country feed is not a 404 | one request |
| WMO | the mirror serves `…/{source_id}/rss.xml`, else the registry resolves the source and its feed answers (`cannot_connect` for an outage, `unknown_wmo_source` only when the registry has no record) | three requests since the mirror's retirement (mirror 404, registry, feed); one for the two sources it still serves |
| GDACS | nothing; the scope is the planet | none |
| BBK | the district's `dashboard/{ars}.json` is not a 404 (`unknown_bbk_region`) | one request |
| AU | nothing; the state is a closed dropdown | none |
| GeoSphere | `getWarningsForCoords` 404s outside Austria (`geosphere_outside_austria`) | one request, the same one a poll makes |
| TWC | nothing; the region is a closed dropdown and its slots are fixed | none |

**Called from the step that collects the value, not from entry creation.** The issue proposed the latter, but several create paths are menu clicks — `wmo_country_wide`, `meteoalarm_country_only`, `gdacs_global` — with no field to attach an error to. Each of those inherits a value an earlier form already put through the check, so validating at the input covers them and keeps every failure renderable. It also halves the wiring: four input steps and their reconfigure twins, rather than all thirty-five create/update sites.

**ECCC is implemented but not wired.** `_validate_province` already rejects anything outside the same 13 codes before the provider check could fire, so calling it from the flow would be dead code — literally uncovered lines. The method exists for the paths the flow does not own.

**A check that cannot answer is not a rejection.** Timeouts and client errors degrade to `cannot_connect`, which re-renders the form; a scope is never blocked on the evidence that we failed to reach something. The timeout is `CONFIG_FLOW_TIMEOUT` (10 s), well under the coordinator's 30: the coordinator can afford to wait out a slow feed because nobody is watching, while a setup form that hangs cannot.

Tests stub the check by default — `conftest.skip_scope_validation`, an autouse fixture — since otherwise every config-flow test would go to the network. Tests that are about validation opt back in with `@pytest.mark.validate_scope`.

### The update listener owns every reload decision

`_async_entry_updated` in `__init__.py` is the single place that decides whether
an entry update needs a rebuild. The reconfigure flow deliberately calls
`async_update_and_abort`, **not** `async_update_reload_and_abort`.

This is not stylistic. Home Assistant deprecated pairing a config-entry update
listener with a reloading config-flow method in 2026.6 — the entry reloads twice
and the two paths can race — and makes it an error in 2026.12. Of the sanctioned
migrations, keeping the listener and dropping the flow's reload is the one that
fits: the alternative, removing the listener and letting the flow reload
unconditionally, would tear down and re-establish the ECCC NAAD stream socket
every time someone nudges a scan interval.

So the listener reloads when entry **data** changed (compared against the
snapshot the coordinator was built from, `entry_data_changed`) or when the
streaming toggle flipped, and otherwise applies options in place. Anything read
once at construction — provider, location, source id, stream wiring — belongs in
the first category; anything read per-poll in `async_apply`, such as
`exclude_marine` and `geocode_prefixes`, belongs in the second. A test asserts
`async_update_reload_and_abort` appears nowhere in the flow modules, since
reintroducing it would break every reconfigure flow on HA 2026.12.

Entry title is derived programmatically from config data (`_compute_device_title`) — no `CONF_NAME` field. Shared by initial setup and reconfigure so the device name stays in sync.

---

## Diagnostics (`diagnostics.py`)

The config-entry diagnostics download (issue #134). The three diagnostic
*entities* are dashboard surfaces; this is the support artifact — one file that
answers "what is this entry actually doing" without asking a reporter to enable
debug logging and paste back a wall of text.

**Read, never re-derive.** Everything in the payload is read off the coordinator
as it stands. The *resolved* config — tracker → coordinates, country entity →
ISO-2, language `auto` → a concrete tag — is the pair the last update recorded
(`coordinator.resolved_config` / `resolved_options`), never a fresh
`_resolve_config()` call. That resolution owns the scope key retention is
decided against (see *Absence handling*), so running it from a diagnostics
download would consume a scope change the next real cycle needs to see. Before
the first refresh lands, the properties fall back to raw entry data, so an entry
that never came up is still diagnosable.

**Failures outlive their recovery.** `_async_update_data` wraps the fetch to
stamp `last_update_failure` and `last_update_failure_time`, and neither is
cleared on the next success — a dump is read after the fact, and "it broke at
04:12 and has been fine since" is what a report needs. The base coordinator
still owns availability, logging and backoff; the wrapper records and re-raises.

**Redaction is the reason the endpoint list is built here.** A diagnostics
download usually ends up in a public issue, so GPS coordinates, the tracker
entity and the MeteoAlarm country-source entity are redacted wherever they
appear. That includes derived values: NWS puts the location into its query
string, so the endpoint is rendered as `…/alerts/active?point=**REDACTED**`
rather than reproduced. The alerts are covered as well. An entry that holds a
position (a GPS or tracker key, whatever mode its scope reports, so MeteoAlarm's
fully-mobile mode counts) lists its alerts without the fields that can name the
place: the geocodes, since an alert at the position names its zone, county or
municipality, and the sender and identifier, since a BBK MoWaS sender is the
district's station code and the identifier repeats it. Each convention row counts
its senders instead of naming them, and the geocode-prefix filter shows how many
prefixes are set, not which.
An NWS entry in local mode (#316) asks by a list of zones around an offset
position. The list is the position to within that offset, so the endpoint is
rendered as `…/alerts/active?zone=**REDACTED**`, a zone code in the last failure
message is replaced, and what the mode did is reported as how many lists were
asked, and whether any alert was in the area asked about, at the position,
nearby or not placed.
The distances are not in it: an alert's area is public, so the distances to a
few of them are the position. Neither is the number of alerts in the area asked
about, which can be compared with the public alerts to find that area.
Credential keys
go through the same list even though no shipped provider authenticates today.
Alert body text and geometry are omitted outright — they are large, and
geometry is already externalized (§2.4) for that reason.

**An alert at a position is not named either.** Alerts are public and each one
states its area, so a reader who can tell which alert an entry holds has the
place back. For an entry that holds a position:

- A row has no `id` and no `entity_id`. The id is a hash of what the feed
  publishes, and the entity id ends in a hash of that id and the entry id, which
  Home Assistant puts in the name of the downloaded file. `has_entity` says
  whether there is an entity.
- `sent`, `onset`, `expires` and `ends` read `past`, `ahead` or `unreadable`.
- `last_change` and `last_saved` give the date (UTC), since the alerts of the
  entry changed when one of them was sent or ended.
- `stored_bytes` is rounded up to the next hundredth of the budget, since the
  size of one polygon to the byte can be looked up.

A row keeps its event, severity and phase. Measured on the 627 alerts NWS had
active on 2026-12-31: event and `sent` together left one forecast office for 99%
of them, and the event alone for 16%. For random places in the contiguous US that
had an alert, with no radius set, the ground a download from an entry in local
mode could have come from had a median of 9,800 km² with the exact values and
31,000 km² without them. That counts the time zone, which Home Assistant adds to
every download. So what is left gives a region in most cases and less than one in
some: a rare event says more, and so do several alerts at once, which a radius
makes likelier.

An entry configured by zone, region or country keeps every field.

**Curated, not `as_dict()`.** The common core pattern is
`{"entry": entry.as_dict(), "data": coordinator.data}`, and both halves are
wrong here. `as_dict()` carries `title`, and a title is the user's to change,
so it can say where they are whatever else is redacted. The title the flow
gives an entry located by coordinates no longer holds them
(`_compute_device_title` reads `CAP Alerts ECCC (location)`, and setup renames
an entry still titled the old way), because Home Assistant prints the title in
its own log when setup is retried. `coordinator.data` is `dict[str, CAPAlert]`
with full description, instruction and geometry, which is what the payload
deliberately omits.

**Everything is sized for a paste.** Alert rows are sparse on the same rule as
`CAPAlert.to_attributes()` (empty, `None` and `False` dropped), capped at
`MAX_ALERT_ROWS` = 25 with the overflow counted in `truncated`, and the totals
above them stay exact whatever the cap drops. Each row names its `entity_id`
from the registry, since a reporter quotes the entity, not the alert id (an
entry that holds a position says only whether there is one, as above). The
resolved pair reports only the keys resolution *changed*: for a static location
with a pinned language it changed nothing, and repeating the stored config there
would bury the entries where it did. Measured on an ECCC entry: 1.5 KB idle,
4.9 KB at seven alerts, 12.4 KB at the cap and above.

**Convention rows are the point.** Once a report involves a per-sender dialect,
the first question is which row matched, and `conventions_for()` returns the row
without saying which key produced it. The payload names the key
(`meteoalarm/vigilance@meteo.fr` vs. plain `meteoalarm`), lists the senders that
landed on each, and renders the row by walking the dataclass — so a rule added
to the table shows up in the next dump with no change here. Hooks render by
function name, stages by slot.

---

## Future Providers

These are documented for architecture planning; the provider protocol accommodates each without changes to the coordinator, sensor, or entity model.

### BoM — Bureau of Meteorology, Australia

The shipped Australian provider (`au.py`) is the state fire and emergency
feeds, not BoM: bushfires and incidents, plus SES weather warnings on
TasALERT. BoM's own weather warnings are a separate feed and remain unbuilt.

- **API**: `https://api.weather.bom.gov.au/v1/warnings` — flat JSON array.
- Returns all active warnings nationally; client-side filter by state/location.
- No CAP urgency/certainty fields — remain empty.
- Severity inferred from title text ("Severe Thunderstorm Warning" → severe).
- Phase values: `new`, `update`, `renewal`, `upgrade`, `downgrade`, `final`, `cancelled`.
- No geometry — zone is `area_id` (e.g. `NSW_FL049`). Location search via `/v1/locations?search=…`.
- Config flow: state selector or GPS.

### DWD — Deutscher Wetterdienst, Germany

Supersedes an earlier sketch here that proposed the `warnapp/json/warnings.json`
JSONP endpoint. That endpoint is a lossy view: DWD publishes real CAP, so the
provider is a CAP consumer rather than a bespoke JSON mapping.

- **Feed**: `https://opendata.dwd.de/weather/alerts/cap/` — CAP 1.2 XML, no auth.
  The tree is *area granularity* (`COMMUNEUNION` / `DISTRICT`) × *product*
  (`DWD` / `CELLS` / `EVENT`) × *mode* (`STAT` snapshot / `DIFF` increment).
  `COMMUNEUNION_DWD_STAT` is the natural fit: a full current-state snapshot,
  which is what `AlertStore`'s authoritative diffing already expects.
- **Bodies**: one zip per language — `…_COMMUNEUNION_{DE,EN,ES,FR,MUL}.zip`,
  each containing one CAP XML per alert. Language selection is a URL choice
  here, not an `<info>` walk, so it sidesteps the multi-info work entirely.
- **Identity**: `2.49.0.0.276.0.DWD.PVW.<epoch>.<uuid>.<LANG>` — a WMO-style OID,
  stable across the update chain, with `<references>` populated. `sha256` of the
  identifier plus `resolve_chain_leaves` applies unchanged.
- **Geometry**: inline `<polygon>` in `<area>`, so `providers/cap.py` and
  `geometry.py` handle it as-is. Geocode scheme is `WARNCELLID`.
- Full CAP classification: `severity` Minor→Extreme, `urgency`, `certainty`,
  `responseType`, and `eventCode` entries (`II`, `LICENSE`, `PROFILE_VERSION`).
- Config flow: warncell ID or region name; language picks the archive.

#### Germany has three routes to DWD, and they are not interchangeable

MeteoAlarm, BBK / NINA (both shipped) and this feed all carry DWD warnings.
Measured 2026-08-07/08, BBK re-measured 2026-09-19:

| | MeteoAlarm `feeds-germany` (shipped) | DWD opendata | BBK / NINA (shipped) |
| :-- | :-- | :-- | :-- |
| Origin | DWD only — 656/656 entries sender `opendata@dwd.de` | DWD | DWD subset + MoWaS / KATWARN / BIWAPP / LHP |
| Severity | all bands: Minor 259, Moderate 318, Severe 79 | all | Warnstufen 3–5 only (12/12 live DWD entries `Moderate` on 2026-09-19, so orange crosses) |
| Granularity | Kreis (`WARNCELLID` `1…`) | COMMUNEUNION *or* DISTRICT | own |
| Geometry | none | inline `<polygon>` | separate `.geojson` fetch |
| Languages | 8 inline | one per archive | 8–9 inline |
| Geocodes | `EMMA_ID` + `WARNCELLID` | `WARNCELLID` | ARS / `AreaId` |

**MeteoAlarm Germany is a pure DWD relay**, so the overlap with a direct DWD
provider is total — but it is not the same slice BBK carries. BBK relays only the
upper warning levels (*"In der Warn-App NINA werden die DWD-Warnungen zu den
Warnstufen 3 bis 5 dargestellt"*), so the yellow "Amtliche WARNUNG" band never
reaches it. Measured: three `severity: Minor` thunderstorm alerts live on the DWD
CAP feed over Berchtesgadener Land, Traunstein and Rosenheim, live 40+ minutes
per their `<references>` chain, while `api31/dwd/mapData.json` and all three
district dashboards returned empty and the BBK API was otherwise healthy
(`mowas` had 8 entries). The same warning batch *is* present in the MeteoAlarm
archive at that `sent` epoch, at Kreis rather than commune granularity. Whether
`Moderate` (orange) crosses the BBK threshold is unmeasured — nothing orange was
live at sampling time.

Consequences for provider design:

- **MeteoAlarm already covers the German weather half**, at every severity band,
  with `EMMA_ID` for the region picker. What a direct DWD provider adds over it
  is narrow: inline polygons and commune-level granularity. Not nothing —
  MeteoAlarm ships no geometry in any country (0 polygons across ~5,900 areas
  sampled over DE/FR/IT/AT), so `geometry_ref` and `bbox` are permanently empty
  for MeteoAlarm entities — but it is a geometry argument, not a coverage one.
- **BBK's civil-protection channels are the real gap.** MoWaS / KATWARN /
  BIWAPP / LHP traffic has no MeteoAlarm equivalent, no DWD equivalent, and no
  other HA path.
- **Cross-provider duplication is real and accepted.** A German user running
  MeteoAlarm alongside a BBK entry gets duplicate entities for every
  Warnstufe 3–5 warning: separate config entries, separate coordinators, no
  cross-entry dedupe. The identifiers do share a core — BBK emits
  `dwd.<OID>.MUL` where MeteoAlarm relays `<OID>.MUL` and opendata
  `<OID>.<LANG>` — so dedupe is a string operation, but it has nowhere to run
  today. If it lands it will be general cross-provider dedupe, not a German
  special case (issue #66).

---

## RFC Schema Alignment (platform v1.0)

The integration implements the `IncidentEntity` contract from `rfc.md` §2.1 to §2.6.

### Phase vocabulary

`phase` attribute values are **lowercase**: `new`, `update`, `cancel`, `expired`. `expired` is computed in `normalize.py` by comparing the alert's retirement time against the current time: `expires`, or for a source row that declares `expires_grace` (NWS, #470) `expires` plus the grace, capped at `ends` (`conventions.retirement_time`). The grace covers only an alert the feed still lists, and not one the row's `grace_exempt` hook names (NWS: a message whose VTEC action is `UPG` or `CAN`, which has no follow-up coming); one that has left the feed ends at `expires` as before; cancelled and expired alerts are dropped inside `store.process`. Automations that string-matched the previous title-case (`"New"` / `"Update"` / `"Cancel"`) must be updated.

### Icon policy

Every alert entity exposes `icon: mdi:…` derived from the event type. `icons.py` holds the shared hazard vocabularies — `INTERNATIONAL_EVENT_SUBSTRINGS`, the EUMETNET taxonomy, and `COMMON_EVENT_SUBSTRINGS`, every source's last resort — and `icon_for` asks the source first: a row's `icon` hook (`providers/<name>_conventions.py`) gets the alert and its lowercased classification event, returns an icon or `None`, and `None` falls through to the common sweep. Unknown events fall back to `mdi:alert`. Severity still drives entity state; the icon indicates hazard.

The hook runs *before* the empty-event check, so a source that classifies on a coded parameter can answer with no event text; a source whose classifier reads text declines an empty event itself. NWS matches full event names, GDACS its fixed hazard names, BBK the DWD `GROUP` code then civil-protection headline needles, AU needles over the event and `IncidentType`, GeoSphere its `warntypid` code; WMO, BBK and MeteoAlarm consult the international vocabulary from inside their hooks ahead of the common sweep. MeteoAlarm classifies on its `awareness_type` code first, and only falls through to text when the code is absent or unrecognized: event text is free-form CAP prose, so it classifies nothing on the 30-odd non-English member services, while the code is the EUMETNET hazard key and is REQUIRED on every MeteoAlarm alert. That table is pinned to MeteoAlarm CAP Profile v2.0 §2.2.17, which is why it has no entry 11 (the profile skips it).

### Platform version

`PLATFORM_VERSION = "2.0"` is exposed on every alert entity as the `incident_platform_version` attribute. Card consumers can branch on this when the contract evolves. The major bumped once, when the NWS envelope fields came off the attribute surface (#292); `docs/frontend_hints.md` carries the migration table.

### bbox

When alert geometry is present, every alert entity exposes a 4-element `bbox: [min_lon, min_lat, max_lon, max_lat]` attribute (derived from Point / LineString / Polygon / MultiPolygon).

### Absence handling

An alert missing from a reconciliation is **retained**, not removed, while it is
still within its published `expires`. `store._retain_on_absence` decides this
from the source's `SourceConventions.absence_policy`, resolved per sender so a
dialect entry can carry its own policy; retained alerts carry `stale=True` and
`last_confirmed`, and fire no event. Absence still terminates when the source
declares `ABSENCE_ENDS` (the only case where absence itself is authoritative,
and a property of the source's contract rather than of any message), when the
query scope changed (`scope_changed`, computed by the coordinator from the
resolved config and options), or when the alert was superseded by a document
the region filter dropped before it reached the store
(`superseded_identifiers`, supplied by the push ingest's live set).

**Retention requires an exit.** An alert publishing no `expires` cannot be ended
by time, so it is retained only when the source can end it some other way:
`lifecycle_removal_reasons` (a terminal vocabulary it publishes) or
`discovers_terminations` (a provider that fetches terminations the active feed
omits — NWS). With neither, absence stays authoritative for that alert, because
retaining it would leave an entity nothing could ever remove. `test_conventions`
guards the combination so a new source cannot land on the default retain policy
with no way out.

The case is measured, not defensive: of 113 WMO authorities serving CAP, 20 of
510 `<info>` blocks carried no `<expires>`, and Macao (`mo-smg-xx`) and Curaçao
(`cw-meteo-en`) published none on any alert, with no `cap:expires` in the RSS
envelope either. Hong Kong omits it on 44% of blocks and China on 16%. WMO has
neither exit, so those alerts terminate on absence.

MeteoAlarm is the one source that declares `ABSENCE_ENDS` (#468). Its country
feeds withdraw a cancelled warning but never list the Cancel, so retaining it
kept a cancelled warning up until its `expires`, sometimes for hours. The
evidence is a 168 h probe on all 38 feeds at the provider's own cadence,
against the WIS2 stream: 1,787 cancelled warnings all left the feed after their
Cancel (median 567 s later), and 3,519 uncancelled ones all left after their
`expires`. None left early and none came back. The MeteoFrance and FMI rows
restate the policy, since a sender row replaces the provider's. FMI's was
held on retain until a merged run kept its id from poll to poll and across a
restart (#496): before that, a finished run handed its id to the next run,
whose own id would have ended as a cancel before the warning started.

A MeteoFrance warning lifted early via a green marker still never reaches the
store as a signal: the `keep` hook drops the marker (see
`meteofrance_is_live_warning` in `providers/meteoalarm_conventions.py` for why
it cannot be forwarded as a terminal record). It ends once the feed withdraws
the lifted bulletin. Whether the feed does that on lifting is unobserved, since
no French warning left the feed early during the probe.

NWS gets an explicit termination signal instead of relying on that fallback:
`NWSProvider._fetch_cancellations` queries `?message_type=cancel` on the
all-messages endpoint, scoped to the same zone or point as the active fetch.
Cancellations are never published to `/alerts/active` — 101 of 101 in a measured
six-hour national window were absent from it — so without this a cancelled alert
would be indistinguishable from a dropped one and would linger to its expiry.
VTEC identity ignores the action code, so a `CAN` product lands on the same
alert id as the warning it ends. An id stays eligible for this lookup for
exactly as long as `store._retain_on_absence` would keep the alert — until its
own expiry passes, or indefinitely when it published none — so a lookup that
fails in the cycle an alert vanishes retries on later cycles rather than
forgetting the alert. The two windows have to match: an expiry-less alert is
retained until an explicit terminal signal, and this lookup is the only way NWS
ever supplies one, so ageing its id out would pin the alert live permanently
while disabling the one mechanism that could end it. Ids kept on that branch
have no timestamp to age them out, so `_MAX_CANCELLABLE_IDS` bounds the set.
Zone scoping is verified
against the live API; **point scoping is not** — if `point=` turns out not to
compose with `message_type=cancel`, GPS-mode entries silently fall back to
expiry-bounded retention, which is safe but lingers.

### Geometry externalization (§2.4)

Full GeoJSON polygons are **not** entity attributes. The coordinator writes them
to a process-wide in-memory `GeometryStore` (LRU-bounded by serialized bytes,
5 MB per config entry, keyed by
`geometry_ref = "{entry_id}:{provider}:{alert_id}:{shape_hash}"`) and entities
expose only the opaque `geometry_ref` handle. An entry evicts only
its own refs (issue #197): a worldwide GDACS scope once held 4.3 MB of what was
a 5 MB global cap, and the first sign that it had pushed a WMO entry's polygons
out was a card drawing an empty frame off a 404. The first eviction on an entry
logs at warning, and the entry's diagnostics report its share of the store and
how many active alerts have a ref the store no longer holds. Nothing is persisted
to `.storage`: geometry is ephemeral, re-fetchable from the feed, and writing
hundreds of KB per poll cycle would accelerate SD-card wear on the Pi-class
hardware much of the HA install base runs on. The store starts empty after a
restart and the next poll refills it.

The `entry_id` prefix is load-bearing rather than cosmetic. The store is a
singleton shared across config entries, so a `{provider}:{alert_id}` key would
collide whenever two entries on the same provider both see an alert — the
overlapping-NWS-zones case — and the second write would win. The same prefix is
what lets `purge_missing()` scope a sweep to one entry's refs.

The trailing segment is a short hash of the serialized geometry (issue #357),
so the ref is content-addressed: a polygon that changes under a stable alert id
(an NWS warning trimmed by an SVS update, a fire perimeter that grew) mints a
new ref, the old one falls out of the active set and is purged the same cycle.
A consumer may cache a ref as immutable, and the attribute changing is its
signal to refetch. ECCC was already safe because the polygon hash is inside its
identity; every other source keeps its id across a shape change. `normalize`
mints only the `{entry_id}:{provider}:{alert_id}` base; the store's
`put_content` appends the hash and hands the full ref back to the coordinator,
which writes it onto the alert. The hash is taken from the same serialization
that measures the polygon for the byte budget, so content addressing adds no
second pass over the geometry: a worldwide GDACS entry's 1.65 MB would
otherwise have cost about 100 ms more per poll on the event loop, three times
that on a Pi.

Consumers fetch polygons out-of-band:

- REST: `GET /api/cap_alerts/geometry/{geometry_ref}` → `FeatureCollection`
- Websocket: `{type: "cap_alerts/geometry", geometry_ref}` → `FeatureCollection`
- REST, per entry: `GET /api/cap_alerts/geometry/entry/{entry_id}` → one
  `FeatureCollection` holding every live alert shape of that entry

All three require HA auth. The coordinator purges refs for expired/cancelled alerts
in the same cycle that drops the entity — the store reflects live state. The old
`CONF_INCLUDE_GEOMETRY` option is gone; its recorder-ceiling footgun no longer
exists because geometry never touches attributes.

The per-entry collection (issue #489) is for a map that draws a location's
alerts: one request to a URL that stays the same while alerts come and go,
where the per-ref endpoints need each entity's `geometry_ref` read first. Each
feature's `id` is the alert id, which stays put when the shape under it
changes; the ref does not. Its `properties` are facts under the entity's own
attribute names (`provider`, `event`, `headline`, `severity`,
`severity_normalized`, `onset`, `expires`, `entity_id`), each left out when
empty, and no styling. The map picks its colors, and not every map picks them
from severity: a source has its own scheme, whose inputs are in the entity's
`parameters` under the source's own names (ECCC's
`layer:EC-MSC-SMC:1.1:Colour`, a GDACS `alertlevel`, a MeteoAlarm
`awareness_level`). A map overlay matches one top-level string property
against the values its user listed, so each parameter with a single value
goes out as a property of its own, flat, and a one-element list (how NWS
publishes every parameter) unwraps to its value. A parameter with several
values or a structure is left to the entity's attribute, and one of our own
names is never a parameter's. An
alert with no shape, or whose shape the store evicted, has no feature. The
body is the sum of the entry's shapes, so the store's per-entry budget bounds
it. It is serialized off the event loop, once for each distinct set of alerts,
shapes and properties, and kept until the set changes or the entry unloads:
the coordinator replaces its data on every poll, so the set is compared by
content. The `ETag` names that set, and a request carrying it gets a 304 with
no body. The response is `private, no-cache` and never a redirect, since a
browser fetching it with the instance's token should not be sent elsewhere.

### Attribute payload budget (`payload.py`)

The recorder refuses to store a state's attributes once the serialized set
exceeds 16,384 bytes: it writes `{}`, so the row keeps the state and loses every
attribute on it. Bounding that payload is `payload.fit_to_budget`, called from
`AlertEntity.extra_state_attributes` — the one place a `CAPAlert` becomes
attributes.

**The unit is the payload, not the field.** `description` and `instruction` used
to be capped at 4,096 bytes each, which failed in both directions at once. A
sweep of 425 live alerts (`scripts/text_size_sweep.py`) found an NWS Tropical
Cyclone Local Statement carrying 8,871 bytes of long-form text that still
serialized to 14,290 — well under the ceiling, and the cap was shredding it for
nothing — while the one alert that *did* overflow, a BC air-quality warning at
19,084 bytes, was only 9,535 bytes of text. Capping text could never have
rescued it. So the cap is gone: `CAPAlert` now carries the full text the source
sent, which is also what `store.process()` diffs against.

Instead the payload is serialized, measured, and trimmed only when it doesn't
fit. Priority decides who pays, strictly — one field's expendable text is spent
in full before the next gives up a byte, because proportional shaving damages the
field the user needs in order to spare the one nobody reads:

1. `description_alt`, 2. `instruction_alt`, 3. `area_desc`, 4. `description`,
   5. `instruction` — both alternates before either primary, since the primary
   is the language the user asked for; the area list before the primary text,
   since a comma-joined run of place names reads as well cut short as whole and
   on a wide alert dwarfs the text (#245); the instruction outlives the
   description within a language, being the protective-action text.

A field trimmed below 160 bytes is dropped instead: a fragment tells a consumer
less than an absence does. Truncation keeps the trailing `…` at a UTF-8
character boundary; `area_desc` backs off further to its last `, ` so the list
ends on a whole name (#245).

The ladder is text only. It once ended on structural rungs: the `geocode_*`
aliases, which duplicated the container outright — 5,510 bytes of the
overflowing alert, the same SGC codes twice — and then NWS's zone URIs, a fixed
prefix on codes `geocodes` also carried. Each came off at the source instead
(#150, #292). Paying duplication back only under pressure would have left every
other alert carrying the same waste.

**Measured the way the recorder measures it.** `db_schema.py` checks
`state.attributes` minus `ALL_DOMAIN_EXCLUDE_ATTRS` **and** minus the entity's
`_unrecorded_attributes`, which is a smaller set than `to_attributes()` returns.
`AlertEntity` declares `parameters` unrecorded — the providers' verbatim
`<parameter>` catch-all, unbounded and source-controlled — so the one term
nothing here can bound drops out of the bound entirely while staying on the state
for templates and the card. `geocodes` joined it in 0.6.1 (#245): it grows with
the area count, and every known consumer reads it off the live state, which the
exclusion never touches. Exporters fed by `state_changed` (InfluxDB, MQTT
statestream) still receive it in full; only the recorder's history goes without.
`distance_km` (#430) is unrecorded for another reason: not its size but that it
changes when nothing else does. The recorder stores a set of attributes once and
points later states at it while it stays the same, and a tracker on the move has
a new distance to every alert on each poll, which would store the text of every
one of them again.
The budget is 15,800 rather than 16,384, reserving 584 bytes for the
`friendly_name` and `icon` HA appends after `extra_state_attributes` returns.

Live result, same sweep after the change: the worst alert fell from 19,084 bytes
to 16,122 on de-duplication alone, records at 14,327 with `parameters` excluded,
and nothing in 443 alerts needed trimming at all. The budget is the backstop it
should be rather than something every big alert runs into.

The backstop then lost once. On 2026-09-30 an ECCC frost advisory for
Saskatchewan covered 291 areas: 14,072 bytes of `area_desc`, 12,245 of
`geocodes` (291 CLC plus 847 SGC codes), 1,837 of text, 28,119 in all. The
ladder deleted all four text fields and was still 10 KB over, so the recorder
dropped the attributes and the entity showed no description — the trim had cost
the user the text and bought nothing (#245). With `geocodes` unrecorded the same
document is 1,201 bytes over instead of 12,319, and the ladder settles it
without touching the text the user asked for: the two English alternates go
(each would survive only as a stub), and the area list loses its last few
names. An alert the ladder still cannot fit is logged at
warning once per alert id, debug thereafter; it used to say so only at debug,
which is why #245 was found in the recorder's log rather than this
integration's.

### Event payload schema (§2.3)

See [`events.md`](events.md) for the full schema, including the project
extensions (`entry_id`, `area_desc`) and the rationale for the
`{entry_id}_{provider}_{alert_id}` `unique_id` shape vs. the RFC's bare
lifecycle hash.

### Sub-incident relationships (§6.3)

`CAPAlert.parent_id` is reserved for linking a sub-incident to its parent
event (the RFC calls out aftershocks-of-earthquake and
evacuation-zone-of-wildfire as motivating cases). The field is present
but never populated in v1; `to_attributes()` skips empty strings so the
attribute stays absent until a future provider sets it. Adding the hook
now means no schema migration when support lands.
