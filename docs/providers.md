# Providers

The user-facing detail behind the README's provider table: how each location
mode filters, every option, and what is particular to each source. Per-field
mappings and the reasoning behind them are in
[`architecture.md`](architecture.md).

## Location modes

GPS and tracker modes keep only alerts whose affected area contains the point.
GeoSphere resolves the point to its municipality itself, and the alert's
polygon is that municipality.

The Australian feeds have no GPS mode: most of their alerts are a location
marker with no polygon, so a point test would drop them. Filter by distance on
the card instead, which reads the marker from `points`.

TWC has no GPS mode either: the bulletins name the threatened coast in text and
zone codes and carry no shape to test a point against.

The MeteoAlarm region picker lists `EMMA_ID` codes for most countries, `NUTS`
codes for some, and area names where a feed publishes no geocodes.

## Options

Every provider:

| Option | Range | Default |
|---|---|---|
| Scan interval | 60–3600 s | 300 |
| Timeout | 5–120 s | 30 |

Per provider:

| Option | Providers | What it does |
|---|---|---|
| Language | ECCC, MeteoAlarm, WMO, BBK, GeoSphere | Which `<info>` block to read. ECCC: `auto`, `en-CA` or `fr-CA`. MeteoAlarm: a two-letter prefix (`en`, `de`, `fr`). WMO: `auto` or any BCP 47 tag the source publishes (`zh-Hans`). BBK: `auto`, `de`, `de-LS` (easy-read German), `en` or one of the app's other translations. GeoSphere: `de` (default, the source text) or `en` (GeoSphere's translation). NWS is English only. |
| Real-time streaming | ECCC | Ingest alerts the moment they are issued, over the NAAD socket. Default on. See [ECCC streaming](#eccc-streaming). |
| Feed source | ECCC, WMO | ECCC: which NAAD GeoRSS host serves polling and backfill. `auto` (default) fetches both hosts and unions them. `alertready` or `pelmorex` pins one. WMO: `auto` (default) reads the feed the weather service publishes itself, and merges in the SWIC mirror where it still answers. SWIC retired the mirror for all but `cn-cma-xx` and `au-bom-en` in October 2026, so a mirror that keeps answering 404 is only re-checked every 30 minutes. `mirror` or `authority` reads one only. Both feeds are revalidated with conditional GETs, and an authority index over 256 KB (`cn-cma-xx`'s is ~950 KB) is re-read every 30 minutes with its last link list standing in between, so a country-wide entry no longer downloads a megabyte a poll. |
| Event types | GDACS | Which hazards to track. All by default. Applied before any geometry is fetched, so narrowing it also cuts fetch cost. |
| Minimum alert level | GDACS, AU | GDACS: `Green`, `Orange` (default) or `Red`, on GDACS's own impact scale. The entity state derives from it too: Green → `minor`, Orange → `severe`, Red → `extreme`. AU: `All` (default), `Advice`, `Watch and Act` or `Emergency Warning` on the Australian Warning System; `All` also keeps the informational tiers below the ladder (planned burns, incidents with no warning). |
| Exclude marine alerts | NWS, ECCC | Drop alerts carrying a marine zone code. Default off. |
| Include test messages | All but GDACS and GeoSphere | Keep alerts the source marks `Test` or `Exercise`, for running an automation end to end against a scheduled drill. Default off: CAP says a test is to be disregarded by every recipient, so they are dropped before they can become entities or fire triggers. Drafts and system messages are always dropped. Tasmania is the exception and is always kept in full, since TasALERT marks real smoke alerts `Test`. The alert's `status` attribute tells them apart. |
| Area codes (prefix match) | All but GDACS, BBK, AU and TWC | Keep only alerts whose area codes start with one of the listed prefixes (`13,37`). See [Area-code narrowing](#area-code-narrowing). |

### ECCC streaming

With streaming on, the GeoRSS feed becomes a startup and reconnect backfill
plus a periodic resync. A diagnostic binary sensor reports the socket state.
Alerts issued while the socket is down are recovered from the NAAD 48-hour
repository, so a reconnect gap does not depend on the GeoRSS index carrying
the alert.

Turning streaming off falls back to GeoRSS polling on the scan interval.

**Deprecation.** The legacy NAAD GeoRSS host (`pelmorex`) was announced to
retire in late September 2026, and still served on 2026-11-16. The surviving
host used to omit some live alerts, and a polling entry misses whatever its
feed leaves out. That gap closed on 2026-10-02, but the host then went five
hours without taking a new alert on 2026-11-06, so `auto` keeps reading both
hosts while both answer. Two configurations raise a repair under
Settings → Repairs:

- Streaming off. Submitting the repair turns streaming back on. Ignore it if
  polling is deliberate.
- Feed source pinned to `pelmorex`. Submitting sets it back to `auto`.

### Area-code narrowing

Opt-in narrowing on top of the location chosen at setup. Codes are
hierarchical, so a shorter prefix covers a wider area: `13` is Hebei, `1307`
is Zhangjiakou. It exists for sources with no per-alert geometry and no region
picker, notably WMO's `cn-cma-xx`, where `13` cuts a country-wide entry from
about 234 alerts to 28. Code lengths vary within a scheme, so prefer the
leading digits over a full code.

## Provider notes

- **ECCC** fetches each alert's CAP XML body, not just the Atom envelope, so
  alerts carry the full headline, description and instruction. Revision
  chains (NEW → UPDATE → CANCEL) collapse to the current leaf.
- **WMO** covers national services with no dedicated provider. EU and US users
  are better served by MeteoAlarm and NWS. Already-expired RSS items are
  skipped before fetch, so high-volume feeds fit the poll timeout.
- **GDACS** has no working per-event CAP endpoint, so the RSS item is the
  record and geometry comes from the episode's GeoJSON. Both GDACS indexes
  are polled and unioned, since neither contains the other. No GDACS alert
  carries an `expires`. Withdrawal from the feed ends it, so retention scales
  with significance: days for a major earthquake, a year for a drought.
  Identity is keyed on event type and event ID, so an episode re-issue
  updates the entity rather than minting a new one.
- **BBK** reads the same CAP the NINA app does, serialized as JSON, with the
  polygons from a separate per-warning GeoJSON. The district scope takes the
  Amtlicher Regionalschlüssel and widens it to the district, which is the
  granularity warnung.bund.de answers at. Weather warnings on the DWD channel
  are the same ones MeteoAlarm Germany relays (levels 3 and up only), so a
  German user running both gets those twice. MoWaS messages carry no expiry
  and end when the feed withdraws them. In GPS and tracker scopes a channel
  index that stops answering is not read as a withdrawal for the first 90
  minutes. Each alert names its channel in the `bbk_channel` parameter.
- **AU** reads one EDXL-wrapped CAP-AU document per state. Severity is the
  Australian Warning System tier (`AlertLevel`: Advice → `moderate`, Watch and
  Act → `severe`, Emergency Warning → `extreme`), not the near-uniform CAP
  severity the feeds publish; WA writes the tier in the headline and the
  provider fills the parameter in. No alert carries an expiry: every feed's
  `expires` is a regeneration TTL, so an incident ends when its feed withdraws
  it. Each alert's location marker is published in `points`, alongside the
  fire-ground polygon where there is one.
- **GeoSphere** asks the Warn API for the configured point and gets back its
  municipality, the municipality's outline and every warning on it, with the
  impacts, recommendations and forecaster's synopsis that the MeteoAlarm relay
  compresses. Coordinates arrive in Austria Lambert (EPSG:31287) and are
  reprojected to WGS84 in-tree, to within a metre. Identity is GeoSphere's
  `warnid`, so a revision updates the entity, and a tracker crossing into the
  next municipality under the same warning keeps it. Don't run it next to a
  MeteoAlarm Austria entry: both carry the same warnings under unrelated
  identifiers, so every warning shows twice. A tracker outside Austria makes
  the entry unavailable rather than reporting all clear.
- **TWC** reads the U.S. Tsunami Warning Centers' per-product slots on
  tsunami.gov, which hold each product's latest bulletin. A region entry
  follows two products, the warning product (Warning, Advisory, Watch,
  ending in a Cancellation) and the information statement product.
  Statements are issued for large earthquakes that pose no threat to the
  region and come in at `minor`, so a trigger set to Moderate or above skips
  them. Identity is the product plus the event, so a Watch upgraded to an
  Advisory updates one entity. Warnings for U.S. zones also reach the NWS
  provider, so an entry here next to an NWS entry for the same coast shows
  each warning twice. A slot holds one bulletin, so if a second event takes
  the slot before the first one ends, the first stays `stale` until its
  `expires`, 1 to 2.5 hours. PTWC's international threat messages are not
  covered yet. Set the scan interval to 60 s: a tsunami bulletin can matter
  within minutes, and a quiet poll there is two requests answered
  `304 Not Modified`.
