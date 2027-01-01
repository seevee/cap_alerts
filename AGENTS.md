# AGENTS.md

This file provides guidance to AI agents working with code in this repository.

## Project Overview

A Home Assistant custom integration (`cap_alerts`) that creates **one entity
per active weather alert**, solving the 16KB attribute limit in `nws_alerts`.
Alert data is modeled using CAP (Common Alerting Protocol) field names via a
`CAPAlert` frozen dataclass. Ships with NWS, ECCC (Environment Canada),
MeteoAlarm, WMO, GDACS, BBK / NINA (Germany), Australian state (NSW RFS,
QFD, DFES, TasALERT), GeoSphere Austria and U.S. Tsunami Warning Center
providers; designed for further
providers (BoM, direct DWD, etc.). It lives in `custom_components/cap_alerts/` and follows
[HA custom component conventions](https://developers.home-assistant.io/docs/creating_integration_manifest).

Companion frontend: [weather_alerts_card](../weather_alerts_card) — the card's
`cap.ts` adapter is a thin passthrough since this integration handles all
normalization.

## Architecture

See `docs/architecture.md` for design rationale (alert identity, field
mappings, provider layer) and `docs/roadmap.md` for planned work. `plans/` is
gitignored scratch for agent planning output — not reference material.

### Entity Model

- **Device**: groups all entities for a configured location
- **Count sensor** (`sensor.cap_alerts_<provider>_alert_count`): `state` =
  number of active alerts, attributes `active`/`upcoming` split it on `onset`,
  `EntityCategory.DIAGNOSTIC`. Where the provider places alerts against the
  entry's position (`places_alerts`: NWS local mode, #316) it counts those at
  the position, and two more sensors exist: `nearby_alert_count` and
  `alert_count_within_radius`. An alert that could not be placed counts as at
  the position
- **Last updated sensor** (`sensor.cap_alerts_<provider>_last_updated`):
  `state` = ISO timestamp of the last change to the alert set (any cycle the
  store fired or parked an incident event, #323), not the last poll;
  `RestoreSensor`, `EntityCategory.DIAGNOSTIC`
- **Alert entities** (`sensor.cap_alerts_<provider>_cap_alert_<slug>_<hash>`):
  one per active alert, dynamically created/removed each poll cycle, marked
  with the custom sensor device class `incident`. The
  device-name prefix is HA's, applied because these set `has_entity_name`; the
  integration only suggests `cap_alert_<slug>_<hash>`
- **Refresh button** (`button.cap_alerts_<provider>_refresh`): forces an
  off-cycle fetch, `EntityCategory.DIAGNOSTIC`
- **Stream connectivity** (`binary_sensor.cap_alerts_eccc_real_time_stream`):
  NAAD socket state, `EntityCategory.DIAGNOSTIC`, ECCC-with-streaming only

### Data Flow

```
Weather API → Provider.async_fetch() → list[CAPAlert]
                ↑ (GeoJSON, Atom/RSS index + CAP XML, CAP-over-JSON, EDXL-DE: per provider)
  Coordinator._async_update_data() calls provider
    normalize_alerts() → sets severity_normalized, phase
    store.process() → diffs vs previous, sets phase_changed, fires HA events
    ├─ CountSensor (state = len), LastUpdatedSensor (last set change)
    └─ coordinator listener → diffs alert IDs vs tracked entities
         → async_add_entities / registry remove
           └─ AlertEntity (finds own CAPAlert by ID in coordinator.data)
```

### File Structure

```
custom_components/cap_alerts/
  __init__.py       # entry setup, coordinator wiring, platform forwarding; owns the shared GeometryStore and registers the REST views + WS command once per HA instance; syncs the ECCC sunset repairs on setup/update/remove
  const.py          # domain, config keys, defaults, user-agent format, and every provider's endpoints, source tables and cadence constants, with the measurement behind each
  config_flow.py    # the composed flow handler (provider menus) + options flow; hassfest requires this exact filename. The options flow reaches a provider only through three registries: its fields (`_OPTIONS_SCHEMAS`), its check of a submission (`_OPTIONS_VALIDATORS`), and its rework of one before saving, which may name a further step of the provider's own (`_OPTIONS_PREPARERS`)
  flows/            # per-provider config flow steps, mixed into the handler above
    __init__.py     # package marker only
    common.py       # validators, schema helpers, the entry-title rule, and the canonical scope key (entry unique_id) shared by providers; PendingOptionsFlow, the options flow's hold on a submission while a provider's further step asks about it
    nws.py          # NWS steps + zone validation; the lookup question after the GPS or tracker form (#316: ask about the position, or the region around it), put before any request that carries the position, with the error of either answer's check shown back on that form; the lookup options (switch, distance in the instance's unit stored as radius_km, hysteresis and remembering for trackers), their validation, and the options step that asks again above 200 km
    eccc.py         # ECCC steps + province validation, language/streaming/feed options
    meteoalarm.py   # MeteoAlarm steps: country, region picker, fully-mobile mode
    wmo.py          # WMO steps: source picker, geocode narrowing, language + feed-source options (authority validated on save)
    gdacs.py        # GDACS steps + event-type/alert-level options
    bbk.py          # BBK steps: Regionalschlüssel (district) form, GPS, tracker; language option
    au.py           # Australian steps: state picker; minimum alert level option
    geosphere.py    # GeoSphere Austria steps: GPS (checked against the API), tracker; language option
    twc.py          # U.S. Tsunami Warning Centers steps: region picker; no provider options
  coordinator.py    # orchestrates provider, feeds list[CAPAlert] to entities; owns device_info; hosts a provider's PushIngest through IngestHost (no transport of its own); provider-neutral post-fetch filters (marine, geocode-prefix); writes/purges geometry refs; translates ProviderError → UpdateFailed once; mints the per-cycle Context the events and entity writes carry (#310); holds events fired before Home Assistant has started and releases them in order once it has (#361)
  diagnostics.py    # config-entry diagnostics download: scope, endpoints, update health, filters, convention rows in effect; redacts location + credentials; for an entry that holds a position (GPS or tracker keys, whatever mode the scope reports) also leaves out what can name the place: the alerts' geocodes, sender and identifier, the senders on each convention row (counted instead), the geocode-prefix values and any NWS zone code in the last failure; for NWS local mode (#316) the provider's local_state, in counts, and the zone dataset in use
  sensor.py         # CountSensor, NearbyCountSensor + AreaCountSensor (only while the provider places alerts; taken out of the registry when it stops), LastUpdatedSensor, AlertEntity (distance_km from the provider's placement), dynamic lifecycle
  button.py         # RefreshButton: on-demand provider fetch (all providers); hands the press's context to the coordinator for that cycle
  logbook.py        # logbook platform (#310): describes the three incident events as Activity rows; discovered by filename, nothing in the manifest
  binary_sensor.py  # StreamConnectivitySensor: NAAD socket state (ECCC streaming only)
  trigger.py        # automation triggers over the incident events (#280): incident_arrived / incident_updated / incident_escalated / incident_downgraded / incident_ended, a target plus a severity threshold, and the timed incident_started (#326: a timer per alert on onset with an offset; no expires twin, CAP expires is message validity)
  triggers.yaml     # the editor's description of each trigger (incident target, one select field); names and the select's options live under `triggers` and `selector` in strings.json
  icons.json        # the editor's icon for each trigger row (#394); entity icons stay in icons.py, they depend on the event type
  model.py          # CAPAlert dataclass + to_attributes()
  conventions.py    # the convention *mechanism*: what a row may declare (SourceConventions: marine prefixes, terminal tokens, severity/identity/keep/icon hooks, language + country resolution, explode/merge pipeline stages, absence policy, expires grace + grace exemption), shared timestamp, episode_id + retirement_time helpers, the ids an episode merge handed out on earlier polls (EpisodeClaims, #496, with export/load for the restart), and the rows in force (register_source / conventions_for); no provider named here
  normalize.py      # shared normalization: severity, phase, state truncation
  schema.py         # the schema library under one name: probatio, imported under the name `vol`
  payload.py        # attribute-payload budget: measures what the recorder measures, trims long-form text then redundant keys in priority order (#150)
  store.py          # alert store: inter-poll diffing, transition detection, event firing (incl. removal_reason) through a fire callable; no hass. Also the restart record codec (RECORD_FIELDS, record_from_alert / alert_from_record) and `restore()`, which seeds a saved record per live alert so the first reconciliation runs the steady-state rules on it (#350)
  restore.py        # AlertRestoreStore: one `.storage/cap_alerts.<entry_id>` file per entry holding each live alert's lifecycle fields (not content), written on set change + at unload/stop, removed with the entry (#350); a RestorableProvider's exported state rides in the same file (#496)
  icons.py          # event-type → mdi dispatch: the row's icon hook first, then the shared international + common hazard vocabularies
  geometry_store.py # in-memory LRU cache of full GeoJSON polygons, keyed by geometry_ref (RFC §2.4); never persisted
  issues.py         # repairs issues owed by an entry's config (#163): ECCC streaming off / feed source pinned to the retiring NAAD host; issue-registry only, no repairs import
  repairs.py        # HA repairs platform: the confirm flows that apply each issue's recommended option; loaded lazily by the repairs component
  views.py          # GET /api/cap_alerts/geometry/{ref} → FeatureCollection; GET /api/cap_alerts/geometry/entry/{entry_id} → every live shape of one entry as one FeatureCollection (#489): feature id = alert id, properties carry the source's single-valued parameters flat, so a map can match the source's own color scheme, body built once per distinct set and kept, ETag + 304, never a redirect
  websocket.py      # cap_alerts/geometry WS command, same payload as the REST view
  providers/
    __init__.py           # AlertProvider protocol (fetch + scope validation + declared conventions), ProviderError, the StreamingProvider / PushIngest / IngestHost protocols, the RestorableProvider protocol (memory a provider wants across a restart, #496), PROVIDER_IDS + get_provider() factory
    cap.py                # shared, provider-neutral CAP 1.2 parsing: XML (parse_cap_alert) and JSON (cap_doc_from_json) into CAPDoc/CAPInfoDoc, resolve_chain_leaves, language-block selection (select_info)
    cap_content_cache.py  # LRU cache for fetched bodies: CAP XML, CAP JSON, GeoJSON (shared: eccc, wmo, gdacs, bbk); `fetch` also says why a body is missing: the host answered 404 or 410, or the fetch failed (#530)
    revalidate.py         # conditional GET for index feeds (#304): per-URL ETag / Last-Modified validators, body replay on 304 (wmo + twc today; AU next)
    geometry.py           # shared CAP shapes → GeoJSON; polygon/point selection, zero-radius circles
    gps.py                # shared GPS-mode helpers: lat,lon parsing, ray-cast point-in-polygon, rings off a CAPAlert geometry
    <name>_conventions.py # one per provider: its SourceConventions row(s), the helpers the row references, its icon classifier, exposed as the CONVENTIONS mapping the provider declares
    nws.py                # NWS GeoJSON API — zone/GPS/tracker; with the local_zones option a GPS or tracker entry runs in local mode (#316): it asks alerts/active?zone= about the lists from nws_matching.py around the lock record's apparent centre, one request per list, halving a list refused with HTTP 500, places the replies against the true position here, and makes the cancellation lookup over the same lists whenever the area has had an alert, in range or not. It never sends the position and never falls back to point=: without the zone data the host supplies (NWSProvider.local, set by nws_local.py) the poll fails. The provider keeps placement (each alert's distance from the position in km, 0 at the position, None when it could not be placed), places_alerts and local_state (counts and one word for where the position stood; nothing a place could be worked out from: no position, zone code, zone count or list length, lock record or distance), for the entities and the diagnostics download. In local mode placement crosses a restart in the entry's restore file (RestorableProvider), so an alert still held but no longer listed keeps its place. Every reply is read record by record (_read_record: one that cannot be read is set aside with one warning per run of such polls, never failing the poll; a geometry that cannot be used is dropped and the alert kept), its pages and any redirect are followed only on api.weather.gov over https (_next_page, _on_service), and a query is read in pieces to MAX_REPLY_BYTES over all its pages before it is parsed
    eccc.py               # Environment Canada NAAD Atom feed (GeoRSS host union + CAP bodies); the index download and its parse are shared by the entries on a session (#420)
    eccc_ingest.py        # NAADIngest (PushIngest): the live document set, admission, heartbeat rebuilds, reconnect/resync backfill, repository recovery (#164)
    naad_stream.py        # NAAD TLS streaming transport: frame reassembly, heartbeats, watchdog, reconnect/backoff — no alert semantics
    meteoalarm.py         # MeteoAlarm (EUMETNET) per-country CAP JSON; the host sends no validators, so a poll asks HEAD and downloads only when Content-Length differs from the body it kept, with a full download every 3 h; one read per country shared by the entries on a session (#446)
    meteoalarm_xml.py     # a MeteoAlarm CAP XML document turned into the country feed's own `{alert, uuid}` shape, so the one reader serves a real-time path too (#56): CAP-namespace elements only, empty elements omitted, CRLF to LF, `incidents` dropped; stdlib + defusedxml, no HA imports. Nothing calls it yet
    wmo.py                # WMO: the authority's own feed (registry record) first, the retired SWIC mirror merged in where it still answers (#333: backs off after 3 x 404), unioned by CAP identifier, RSS or Atom index → CAP XML; per-language <info> selection; Buddhist-Era year fix; a heavy authority index is re-read every 30 min with its last link list standing in (#309); the poll fails when documents are listed and none could be read, with at least one fetch failing (#530); an `http://` document link that fails is asked for once more over `https://` (#539)
    gdacs.py              # GDACS: two global RSS indexes unioned → CAPAlert (no CAP body exists); per-episode GeoJSON geometry, RSS-stage filters, eventid-based identity; a failed index is stood in for by its last good read for 90 min
    bbk.py                # BBK / NINA (Germany): district dashboard or five channel indexes → CAP-over-JSON documents + per-warning GeoJSON; MoWaS/KATWARN/BIWAPP/LHP + DWD relay; a failed channel index is stood in for by its last good read for 90 min (#453)
    au.py                 # Australian state feeds (NSW RFS, QFD, WA DFES, TasALERT): one EDXL-DE document per state → CAP-AU alerts; AlertLevel tier drives severity, marker circles → points, expires dropped (regeneration TTL)
    geosphere.py          # GeoSphere Austria Warn API: one getWarningsForCoords per poll → the municipality's warnings (GeoJSON, not CAP); identity is warnid; geometry reprojected
    austria_lambert.py    # EPSG:31287 (MGI / Austria Lambert) → WGS84 without pyproj: LCC 2SP inverse + EPSG:1618 Helmert, nesting-preserving coordinate walker
    nws_zone_data.py      # the NWS zone dataset on disk (#316): one fixed path in .storage, loads only a file whose SHA-256 is in KNOWN_ZONE_DATA (every published dataset, so an older file survives an upgrade), read in the executor on first use and never at setup, one ZoneSet shared by the entries that hold it and dropped when the last lets go
    nws_zone_fetch.py     # puts the NWS zone dataset on disk (#316), only when asked, assuming the server is hostile: https and caller-allowed hosts only, redirects followed by hand, no transfer decompression, a size ceiling and a timeout, the exact dataset asked for by SHA-256 (an older published one is refused), verified before writing, written to a private .part file made new each time and renamed, then swapped in memory; every failure carries a reason and leaves the fixed path untouched; async_adopt_zone_data accepts a hand-supplied file through the same check. async_remove_zone_data deletes the file under the same lock and never raises; async_remove_entry calls it when the last local-mode entry is deleted, and with the integration's last entry
    nws_zone_release.py   # where the NWS zone dataset is published (#316): ZONE_DATA_RELEASES maps each KNOWN_ZONE_DATA hash to the release tag it is attached to by scripts/publish.sh --zone-data, WANTED_ZONE_DATA is the newest, published_url() the asset address, ASSET_HOSTS the hosts a redirect may lead to; async_install_published_zone_data(hass, progress=) is the one call a form step or a repair makes. Nothing calls it yet
    nws_zones.py          # local NWS zone resolver (#316), stdlib only, no HA imports: ZoneSet.from_lines reads the line-per-zone dataset (header counts, end-of-file line, SHA-256; refuses a partial file), nearby zones for the request, containing zones with the land-sea rule for matching, tracker hysteresis
    nws_offset.py         # where the NWS zone request is calculated from (#316), stdlib only, no HA imports: an apparent centre a random 15 to 35% of the radius (never from a range below 24 to 56 km) from the true position, a request radius enlarged by the largest possible offset plus the hold distance, and lock records in one LockStore for the whole installation: each entry (owner) has its own record in force; the record used at a position is the nearest within the asker's hold (never under MIN_HOLD_KM, 50 km), given up only for one nearer by SWITCH_MARGIN_KM, so devices in one place agree whatever road they came by; a record keeps the middle of the 2 km square its place is in (grid_point), never the place, and SLACK_KM covers the difference; seed() puts a record on each fixed point first (a list read whole says which points are seeded, one that cannot be read whole only adds to them, and the spacing is capped at 160 km like min_hold_km, the longest hold a record may keep); claim() tells it the entries' radii so a record is drawn from the widest offset range; as_dict/from_dict/salvage carry it to and from storage
    nws_lock_data.py      # the NWS lock records on disk (#316): one file for the installation, .storage/cap_alerts.nws_locks, shared by every entry in local mode through async_get_lock_data (read when the first entry takes it up, written and dropped when the last lets go, one pending write however many entries ask); written through Store (atomic, owner-only, delayed) and read here, not by Store, so that a damaged file is repaired and written back whole instead of being set aside: bad records left out, a file cut short or overwritten in part salvaged record by record, an oversize file read to a ceiling, a newer version not guessed at; kept while any entry is in local mode, without a time limit when local mode is only turned off or an entry that never used it is removed, and for LOCK_KEEP_DAYS (90) after the last entry with a part in it is removed (in local mode, or left it and still holding a record), marked with that day (an entry in local mode set up within it takes the records up and the mark goes; after it, the file is deleted at the next start with no entry in local mode, async_drop_if_expired)
    nws_local.py          # what Home Assistant supplies an NWS entry in local mode (#316): at setup it takes up the shared lock records (nws_lock_data.py), claims every local-mode entry's radius and remember setting so a record drawn suits them all, and sets NWSProvider.local with the entry's name; on each poll it hands over the shared dataset (nws_zone_data.py, read on the first poll, never at setup), the installation's fixed points (async_fixed_points: the configured home, fixed local-mode entries, every zone) for seeding, and schedules a write when a record was made or taken up; async_local_scope_error is the check a form makes of a scope that will ask by region (dataset usable, a fixed position in a zone or within the radius of one), made against the dataset and never with NWS
    nws_matching.py       # which NWS alerts are within the radius of a point, decided locally (#316), no HA imports: request_codes names every zone in the circle it is given (the enlarged circle around the apparent centre from nws_offset.py, never the true position) and split_codes divides a list too long for one request; place_alerts marks each alert in the reply as here (what point= would return: polygon alerts by exact containment, zone-only alerts through zones within each zone's simplification tolerance of the point, land-sea rule banded the same way) or nearby with its distance, and discards only what can be shown to lie beyond the radius; strict_zones reproduces point=
    twc.py                # U.S. Tsunami Warning Centers: a region's two product slots on tsunami.gov (revalidated) → each one's latest CAP bulletin; identity is product + incident, identifier/references product-qualified (PTWC reuses them across products), Tsunami Cancellation ends
  manifest.json
  strings.json      # every user-facing string: flow steps, options, errors, repairs, triggers; translations/en.json mirrors it exactly (test_translation_keys_in_sync)
  translations/
  brand/            # icon + dark icon (png, @2x, svg), shipped in-tree since HA 2026.3
```

### Key Design Decisions

- `CAPAlert` dataclass has all fields optional except `id` — accommodates
  providers with varying completeness
- `to_attributes()` serializes only non-empty fields (sparse attributes)
- The bound on attributes is the serialized payload, not per-field text caps:
  `payload.fit_to_budget` measures the set the recorder measures and trims in
  priority order only when it overflows (issue #150). `CAPAlert` keeps the
  full text either way
- Dynamic entity lifecycle: alert entities are created/removed per coordinator
  update via `_sync_alert_entities()` callback
- Reconfigure flow for identity/location, options flow for behavior (polling
  interval, timeout, language, area-code narrowing)
- No `CONF_NAME` — entry title derived programmatically from config data
- Config-flow scope validation lives on the provider (`async_validate_config`),
  returns a `strings.json` error key or `None`, and is called from the step
  that collects the value — not from entry creation, since several create
  paths are menu clicks with no form to report on
- Entry `unique_id` is a canonical scope key
  (`flows/common.py::compute_scope_key`), so one scope means one entry; every
  create/update path goes through `ScopedEntryFlowMixin` rather than
  `async_create_entry` directly
- `entry.runtime_data` (typed as `CAPAlertsConfigEntry`) instead of
  `hass.data[DOMAIN]` dict
- First fetch by core state (#404): on a running instance
  `async_config_entry_first_refresh()` blocks setup, so a bad scope fails as
  `ConfigEntryNotReady`; at boot it runs as an entry background task, so no
  source holds Home Assistant's startup
- Normalization happens at the integration level (severity, zones, phase), not
  in the card

## Build & Test Commands

Test/lint/typecheck deps are pinned in `requirements_test.txt` and used by
`.github/workflows/ci.yml`. Mirror CI locally with a venv:

```bash
# One-time setup (system Python on Arch is PEP 668-locked)
python3 -m venv .venv
.venv/bin/pip install -r requirements_test.txt

# Tests (same invocation CI runs)
.venv/bin/python -m pytest tests -q --cov --cov-fail-under=98
.venv/bin/python -m pytest tests/test_store_payload.py   # single file
.venv/bin/python -m pytest -k normalize                  # pattern

# Config flow is gated separately, at 100% (quality scale's number)
.venv/bin/coverage report \
  --include='custom_components/cap_alerts/config_flow.py,custom_components/cap_alerts/flows/*' \
  --fail-under=100

# Lint + format (CI checks custom_components/, tests/, and scripts/)
.venv/bin/ruff check custom_components/ tests/ scripts/
.venv/bin/ruff format --diff custom_components/ tests/ scripts/

# Type checking (the integration only — scripts/ is standalone dev tooling).
# mypy.ini sets strict = True; ruff.toml pins the lint selection explicitly.
.venv/bin/mypy custom_components/cap_alerts

# Config flow, against a running HA instance (stdlib only, no venv needed).
# Read-only: submits nothing that commits, aborts every flow it opens.
scripts/flow_walk.py [--skip-network]
```

`scripts/verify.sh` runs every gate above in one go and prints a single
sha-anchored summary line; paste that line into the PR body rather than
paraphrasing it. `--flow` adds `flow_walk.py`, which is off by default because
it walks the deployed instance, not the working tree.

`flow_walk.py` is the check the unit tests can't make: it walks every menu,
form, and options schema through HA's own flow manager on a deployed instance.
Run it after any config-flow change, and before a prerelease. A new provider
adds its rows to `SETUP`, `RECONFIGURE`, and `OPTIONS_SCHEMA` there.

`scripts/wmo_bucket_probe.py` (stdlib only, read-only) reports what the WMO
provider would see on the cap-sources bucket feeds behind the registry: item
counts, `cap:` extensions, body status and expiry. It is the measurement
behind the WMO feed-source design (#210); re-run it before changing the
body-level filters.

`scripts/wmo_source_sweep.py` (read-only, run with the project's virtualenv)
polls every WMO registry source once with the integration's own provider and
sorts them into six rows: `ok`, `empty`, `gone` (every listed document
answered 404 or 410), `unreadable` (the poll fails under #530), `index-failed`
and `index-timeout`. It stops asking a source for documents once one has been
read, and for an unreadable source with `http://` links it asks up to three
once more each way. Its first run, on 2026-12-31 over 140 sources, found two
unreadable: PAGASA (a broken certificate chain) and South Africa, whose
`http://` links the provider has since read over `https://` (#539). Run it
before a prerelease, since an unreadable source is an entry that shows
unavailable. A row is one reading: indexes time out and recover within
minutes, so look twice before acting on one. `tests/test_wmo_source_sweep.py`
holds the six rows, the early stop and the https retry against made-up feeds.

`scripts/twc_slot_probe.py` (stdlib only, read-only) walks every tsunami.gov
product slot and reports the bulletin each holds, identifier collisions across
slots, and conditional-GET support; `--discover` brute-forces the slot space,
since a slot 404s until its product is first issued (#298).

`scripts/build_zone_dataset.py` (needs `pyshp`, build-time only) turns NWS's
public zone and county shapefiles into the dataset `providers/nws_zones.py`
reads (#316). The same inputs always give the same bytes, and a manifest
written beside the dataset records each source's hashes and the settings. A
release build adds `--tail-eps 0.02 --gzip` (Alaska is simplified more
coarsely), which is what `tests/test_zone_dataset_acceptance.py` builds with.
A ring that collapses under simplification is dropped only when it lies
wholly inside its zone as built, and is otherwise kept at a finer tolerance:
the first build dropped them all and left 12,323 places out. The builder
refuses to write, exit 2, when a zone has no outline or a record cannot be
placed (`--allow-absent` and `--allow-unusual-source` override), and when the
reader refuses what it built. The dataset is not committed.
`scripts/publish.sh --zone-data` attaches it as an asset on the code release
that pins its hash (#450, steps in `CONTRIBUTING.md`). `v0.9.0-alpha.3`
carries the one dataset published so far; later releases carry no copy.

`scripts/check_zone_dataset.py` (needs `pyshp`, read-only) is the check to
run between building and publishing. It reads the shapefiles again and asks
ten questions of the dataset, listed at the top of the script, and exits 1 if
any fails. It also reports how many outlines overlap the rest of their zone:
a zone's rings are one even-odd set, so the area two of them share is in
neither, and only the tolerance band finds the zone there.

Both scripts use the integration's `nws_zones` module when the process has
already imported it and load its file only where nothing has, so a process
never holds two copies (the import rule under Verification) and a machine
without Home Assistant can still build and check.
`tests/test_build_zone_dataset.py` holds both scripts to this on small
made-up shapefiles (skipped without `pyshp`).
`tests/test_zone_dataset_acceptance.py` runs the ten questions on NWS's real
shapefiles when `CAP_ALERTS_ZONE_SOURCES` names their directory; nothing sets
it today, so those tests always skip. The same file holds the two checks of the
local mode that need the real zones: that a request made from an apparent
centre names every zone a position needs, and that a tracker's minimum hold
shows nothing but the position's own alerts where zones are smaller than it.

`scripts/nws_zone_parity.py` (read-only, run with the project's virtualenv)
checks that local resolution plus local matching returns the same alerts as
`alerts/active?point=`, on points it picks from the day's live alerts; re-run
it on days with real weather. `scan` shows where polygon warnings are in
effect, and `run --storm` aims the check at those areas. It makes the
request the local mode makes (zones around an apparent centre from
`providers/nws_offset.py`, covering the entry's radius, 0 unless `--radius`
is given, and the 50 km minimum hold; split when the list is long), places the alerts
with the integration's own matching (`providers/nws_matching.py`), and
compares those placed here with `point=`: `MATCH`, `MATCH+` (everything
`point=` returned, plus alerts that only the tolerance admitted: a zone
within it, or a containing zone whose edge is within it) or `DIFFER`. Only
`DIFFER` fails. A point that differs is written to disk at once with both
replies, in a `*-probe-*.jsonl` file that git ignores.
`tests/test_nws_zone_parity.py` runs the check against a stand-in for the
service, so the three verdicts, the splitting of a long request and the
reach of the hold are tested without the network.

`scripts/nws_local_cost.py` (read-only) measures what a local-mode poll
costs. `time` needs no network: it reports how long this machine takes to
load the dataset, list the zones for a request and place a reply, at five
radii from 0 (the default) to 400 km, and is meant to be run on the hardware in question (on Home Assistant
OS, inside the core container with `--integration /config`). `size` asks the
live service for what a poll would ask and reports the requests, the alerts
and the bytes received and decompressed; run it on a busy day. Its requests
name zones around an offset centre and never a position.

`scripts/meteoalarm_xml_pairs.py` (read-only, run with the project's
virtualenv) captures MeteoAlarm warnings both ways, the feed's JSON entry and
the per-warning CAP XML, a few per country feed chosen for variety. It is the
measurement behind `providers/meteoalarm_xml.py` (#56): its first run, on
2026-11-29, took 63 pairs from 35 feeds and found the four rules the
transcoder applies. Eight of those pairs are the fixtures in
`tests/fixtures/meteoalarm_xml_pairs/`. `tests/test_meteoalarm_xml.py` runs the
same two checks over a fresh capture when `CAP_ALERTS_METEOALARM_PAIRS` names
its directory; nothing sets it, so that test always skips in CI. Re-run both
before changing a rule. A full capture downloads about 29 MB.

`scripts/charset_probe.py` (stdlib only, read-only) decodes every feed and a
sample of CAP bodies the way aiohttp's `resp.text()` does (header charset, else
strict UTF-8) across the WMO registry, the live SWIC mirror feeds, AU and ECCC,
and lists any that would raise `UnicodeDecodeError`. Its first run, on
2026-11-02, found none, which is why #371 is containment rather than
a decoder rework; re-run it before changing how bodies are decoded.

`scripts/startup_sample.py` (stdlib only) reads one boot's
`home-assistant.log` and prints each entry's first-fetch time and attempts; the
startup evidence page (#358) is built from it. It needs
`homeassistant.setup: info` and `custom_components.cap_alerts.coordinator:
debug` in the logger config for that boot.

`scripts/capture_hero.js` photographs the README hero's three panels from a
running instance (device page, Add trigger list, an editor sidebar held only in
memory; nothing is saved), and `scripts/compose_hero.py` builds
`docs/img/hero-*` from them. Capture needs Playwright, taken from the card
repo's `node_modules` by default, and `HA_TOKEN`; it fails if any trigger row
renders without its icon. Pick an English entry with three or more live alerts
(#395).

`scripts/dev_deploy.sh` (rsync over ssh) copies `custom_components/cap_alerts/`
to a Home Assistant on another machine and restarts it, for trying a change
against a live instance. It reads `HA_DEV_SSH` and `HA_DEV_CONFIG`, and
optionally `HA_DEV_RSYNC_PATH` and `HA_DEV_RESTART_CMD`; the header has each.
The scripts that talk to a running instance take its address from `--url`,
`--host` or `HA_URL` and default to `http://localhost:8123`. Keep these in
`.envrc`, which is gitignored: they name one person's machines.

`scripts/feed_vocab_probe.py` (stdlib only) diffs each provider's live feed
vocabulary against `scripts/feed_vocab_baseline.json`; a scheduled workflow
runs it daily and files anything new as a `provider-drift` issue. See
`docs/provider-watch.md` for the response playbook and the per-provider
announcement channels.

Coverage settings live in `.coveragerc`. Both floors are ratchets: raise them
as gaps close, never lower one to make a PR pass.

The changelog is generated by `git-cliff` (pinned in `requirements_test.txt`)
and only ever lists GA releases: `scripts/release.sh` regenerates it on a GA
cut with a `--tag-pattern` that hides prerelease tags, and leaves it alone on
a prerelease. Regenerating by hand without that pattern splits every past GA
section into its alphas. See `CONTRIBUTING.md`.

## Agent Rules

### Before editing
- Read every file before referencing or modifying it
- Read `AGENTS.md` and `docs/architecture.md` for project context
- Do not invent architecture that doesn't exist in the repository

### Modifying code
- Only modify files identified as in-scope for the task
- Never introduce unrelated refactors or fix pre-existing issues outside
  changed files
- Do not change public interfaces without user confirmation
- Follow dependency order: model → providers → coordinator → sensor →
  config_flow → __init__

### Verification
- Run tests before presenting results; fix any new failures introduced
- `tests/test_property_*.py` are Hypothesis property tests over the parsers
  (CAP XML and JSON, rings and geometry, normalization, the payload budget).
  A failure prints a `Failing test case`; pin it with `@example` before fixing
- Tests import the integration through `custom_components.cap_alerts.*` and
  nothing else. No loading a module a second time by path, and no fabricating
  `homeassistant.*` or `cap_alerts.*` entries in `sys.modules`: a second copy of
  a module shadows the real one for the rest of the session, which made the
  suite's result depend on collection order until #137 removed the pattern.
  `tests/test_import_hygiene.py` pins it. Where a test needs HA behavior it
  can't get for free, patch the specific name (`monkeypatch.setattr`), don't
  replace a module.

### Git discipline
- `main` is protected: all changes go through PRs
- Never auto-commit, push, or open PRs — defer to the user
- Commit format: `type(scope): description` (types: feat, fix, docs, refactor,
  test, chore)
- Branch format: `<type>/<slug>`, with the same type the commits will carry
  (`feat/<slug>`, `fix/<slug>`, `docs/<slug>`, …)

### Prose line wrapping

Wrap by surface, not by habit:

- **Commit messages** — hard-wrap the body at ~72–78 columns. `git log` is a
  fixed-width surface, and `cliff.toml` only interpolates the *subject* into
  `CHANGELOG.md`, so body length is otherwise free.
- **Markdown in the repo** (`AGENTS.md`, `docs/`, `README.md`) — hard-wrap at
  ~80. These are read in editors and reviewed as diffs, where wrapping keeps
  changes line-granular.
- **GitHub issue bodies, PR bodies, and comments** — do *not* hard-wrap. One
  line per paragraph. Markdown reflows the rendered output either way, so
  wrapping buys nothing there; meanwhile tables and long URLs can't be wrapped
  (leaving one document in two styles), and editing a wrapped body in GitHub's
  soft-wrapping web editor re-wraps it raggedly.
