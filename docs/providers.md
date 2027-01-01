# Providers

What each provider covers, the options it takes, how its alerts end, and what
it overlaps with. Per-field mappings and the reasoning behind them are in
[`architecture.md`](architecture.md); how an alert ends in general is in
[`events.md`](events.md#absence-is-not-termination).

## Running two providers

Three pairs carry the same warnings under unrelated identifiers, so running
both shows each one twice. Pick one of each pair for a given place.

| Pair | What overlaps |
|---|---|
| [BBK](#bbk) and [MeteoAlarm](#meteoalarm) Germany | DWD weather warnings of level 3 and up |
| [GeoSphere](#geosphere) and [MeteoAlarm](#meteoalarm) Austria | Every GeoSphere warning |
| [TWC](#twc) and [NWS](#nws) on the same coast | Tsunami warnings for U.S. zones |

## Options

Every provider takes a scan interval (60–3600 s, default 300) and a timeout
(5–120 s, default 30). The rest are per provider, and each provider's section
says what its values mean.

| Option | Providers | Default |
|---|---|---|
| Language | ECCC, MeteoAlarm, WMO, BBK, GeoSphere | `auto`, GeoSphere `de` |
| Real-time streaming | ECCC | on |
| Feed source | ECCC, WMO | `auto` |
| Event types | GDACS | all |
| Minimum alert level | GDACS, AU | GDACS `Orange`, AU `All` |
| Exclude marine alerts | NWS, ECCC | off |
| Ask about the region | NWS, by GPS or tracker | off |
| Nearby alerts: distance | NWS, by GPS or tracker | 0 |
| Movement before a new region | NWS, by tracker | 50 % |
| Remember the region of each place | NWS, by tracker | on |
| Include test messages | All but GDACS and GeoSphere | off |
| Area codes (prefix match) | All but GDACS, BBK, AU and TWC | none |

**Include test messages** keeps alerts the source marks `Test` or `Exercise`,
for running an automation end to end against a scheduled drill. It is off by
default because CAP says a test is to be disregarded by every recipient, so
they are dropped before they can become entities or fire triggers. Drafts and
system messages are always dropped. The alert's `status` attribute tells a
test apart.

**Exclude marine alerts** drops alerts carrying a marine zone code.

**Area codes** is opt-in narrowing on top of the location chosen at setup: keep
only alerts whose area codes start with one of the listed prefixes (`13,37`).
Codes are hierarchical, so a shorter prefix covers a wider area: `13` is
Hebei, `1307` is Zhangjiakou. It exists for sources with no per-alert geometry
and no region picker, notably WMO's `cn-cma-xx`, where `13` cuts a
country-wide entry from about 234 alerts to 28. Code lengths vary within a
scheme, so prefer the leading digits over a full code.

GPS and tracker modes, where a provider has them, keep only alerts whose
affected area contains the point.

## NWS

U.S. National Weather Service. Locate by zone ID (`ILZ014`, comma-separated
allowed), GPS or tracker. English only.

**What it asks NWS.** An entry located by GPS or a tracker is asked one more
question at setup, and again when it is reconfigured: what Home Assistant
should ask the National Weather Service.

- *Ask about this location* sends the exact coordinates on every check, and
  NWS picks the alerts that apply. This is what the integration has always
  done, and setup checks the point with NWS before it creates the entry.
- *Ask about the region around it* sends a list of weather zones instead,
  the zones around a point some distance from yours, and Home Assistant works
  out which of the alerts in the reply apply to you. Setup checks the position
  against the map on your system and sends nothing. The alerts are the same.

The region lookup needs NWS's map of weather zones on the system, about 4 MB,
as `.storage/cap_alerts.nws_zones.jsonl.gz`. The file is an asset of the
[`v0.9.0-alpha.3`](https://github.com/seevee/cap_alerts/releases/tag/v0.9.0-alpha.3)
release. Without it the form refuses the region lookup and changes nothing:
the integration never falls back to sending the position.

The point the region is drawn around is 24 to 56 km from yours at the default
distance, in a direction chosen once and kept, so repeated checks say nothing
more. That hides where you are now and where a tracker rests. It does not hide
the line of a long journey: a tracker that crosses several regions shows the
route it took, region by region.

The same choice is in the options as a switch, with three settings beside it:

- **Nearby alerts: distance.** At 0, the default, the entry holds the alerts
  that apply at its position. Set a distance and it also holds the alerts
  that far away, each with a `distance_km` attribute, and two more count
  sensors appear: nearby alerts, and all alerts within the distance. Shown in
  miles on an instance set to them. Above 200 km the form asks you to
  confirm, because a check then asks about many more zones (at 400 km, the
  most it takes, 1 to 11 requests where it is usually one).
- **Movement before a new region** (trackers). How far the tracker may move,
  as a percentage of the distance, before the region is worked out again.
  Never less than 50 km. It does not change which alerts you get.
- **Remember the region of each place** (trackers). A place visited again is
  asked about through the same region as before. The record is one file for
  the installation, shared by every entry that asks about a region.

**How alerts end.** NWS never lists a cancellation among its active alerts,
so the provider fetches cancellations separately, and a cancelled alert ends
in the poll it was cancelled. An alert still listed past its `expires` is kept
for up to six hours, or until its `ends`, while its follow-up is due.
Otherwise an alert missing from the feed stays, marked `stale`, until its
`expires`.

**Overlaps** [TWC](#twc) on tsunami warnings.

## ECCC

Environment and Climate Change Canada. Locate by province code (`ON`), GPS or
tracker. Each alert's CAP XML body is fetched, not just the feed entry, so
alerts carry the full headline, description and instruction. A revision chain
(NEW → UPDATE → CANCEL) collapses to its latest message.

**Language** is `auto`, `en-CA` or `fr-CA`.

**Real-time streaming** ingests alerts the moment they are issued, over the
NAAD socket. The GeoRSS feed then becomes a startup and reconnect backfill
plus a periodic resync, and a diagnostic binary sensor reports the socket
state. Alerts issued while the socket is down are recovered from the NAAD
48-hour repository, so a reconnect gap does not depend on the GeoRSS index
carrying the alert. Turning streaming off falls back to GeoRSS polling on the
scan interval.

**Feed source** picks which NAAD GeoRSS host serves polling and backfill.
`auto` fetches both and unions them, `alertready` or `pelmorex` pins one. The
legacy `pelmorex` host was announced to retire in late September 2026 and
still served on 2026-11-16. The surviving host used to omit some live alerts.
That gap closed on 2026-10-02, but the host then went five hours without
taking a new alert on 2026-11-06, so `auto` keeps reading both while both
answer. Two configurations raise a repair under Settings → Repairs:

- Streaming off. Submitting the repair turns streaming back on. Ignore it if
  polling is deliberate.
- Feed source pinned to `pelmorex`. Submitting sets it back to `auto`.

**How alerts end.** ECCC publishes a status for each area, so an alert ends
when the feed says so, and a missing one stays `stale` until its `expires`.

## MeteoAlarm

EUMETNET's European aggregator, about 37 national services. Locate by country
(`DE`), with an optional GPS filter or a region picker. The picker lists
`EMMA_ID` codes for most countries, `NUTS` codes for some, and area names
where a feed publishes no geocodes.

**Language** is a two-letter prefix (`en`, `de`, `fr`).

**How alerts end.** MeteoAlarm feeds withdraw a cancelled warning without
listing the Cancel, and a week of measurement showed they withdraw nothing
else early, so a warning ends when it leaves the feed. Météo-France forecast
days are merged into one alert per episode, see
[`events.md`](events.md#meteofrance-episodes).

**Overlaps** [BBK](#bbk) in Germany and [GeoSphere](#geosphere) in Austria.

## WMO

The WMO Severe Weather Information Centre, plus each service's own feed:
about 100 national services with no dedicated provider. EU and US users are
better served by MeteoAlarm and NWS. Locate by source ID from the live SWIC
registry (`mx-smn-es`), with an optional GPS filter.

**Language** is `auto` or any BCP 47 tag the source publishes (`zh-Hans`).

**Feed source.** `auto` reads the feed the weather service publishes itself
and merges in the SWIC mirror where it still answers. SWIC retired the mirror
for all but `cn-cma-xx` and `au-bom-en` in October 2026, so a mirror that
keeps answering 404 is only re-checked every 30 minutes. `mirror` or
`authority` reads one only. An authority index over 256 KB (`cn-cma-xx`'s is
about 950 KB) is re-read every 30 minutes, with its last link list standing in
between, so a country-wide entry doesn't download a megabyte a poll.

**How alerts end.** Most authorities publish `expires`, and a missing alert
stays `stale` until then. A few publish none, and theirs end when they leave
the feed.

## GDACS

The Global Disaster Alert and Coordination System: earthquakes, cyclones,
floods, volcanoes, droughts, wildfires and tsunamis worldwide. Locate
worldwide, by GPS or by tracker. There is no per-event CAP, so the RSS item is
the record and the shape comes from the episode's GeoJSON. An episode re-issue
updates the alert rather than creating a new one.

**Event types** picks the hazards to track, all by default. It applies before
any shape is fetched, so narrowing it also cuts fetch cost.

**Minimum alert level** is `Green`, `Orange` or `Red`, on GDACS's own impact
scale. The entity state follows it: Green → `minor`, Orange → `severe`,
Red → `extreme`.

**How alerts end.** No GDACS alert carries an `expires`, so one ends when it
leaves the feed. Retention scales with significance: days for a major
earthquake, a year for a drought. When one of the two indexes fails, its last
good read stands in for up to 90 minutes, so its alerts don't end on an outage.

## BBK

German federal civil protection, the backend of the NINA app: MoWaS, KATWARN,
BIWAPP, LHP flood warnings and DWD weather warnings of level 3 and up. Locate
by district (Amtlicher Regionalschlüssel, `09564`, widened to its district),
GPS or tracker. Each alert names its channel in the `bbk_channel` parameter.

**Language** is `auto`, `de`, `de-LS` (easy-read German), `en` or one of the
app's other translations.

**How alerts end.** MoWaS messages carry no expiry and end when the feed
withdraws them. In GPS and tracker scopes, a channel index that stops
answering is not read as a withdrawal for the first 90 minutes.

**Overlaps** [MeteoAlarm](#meteoalarm) Germany on DWD warnings.

## AU

Australian state fire and emergency services: NSW (RFS), Queensland (QFD),
Western Australia (DFES) and Tasmania (TasALERT), bushfires and incidents,
plus SES weather warnings on TasALERT. Locate by state. There is no GPS mode:
most alerts are a location marker with no polygon, so a point test would drop
them. Filter by distance on the card instead, which reads the marker from
`points`.

Severity is the Australian Warning System tier, not the near-uniform CAP
severity the feeds publish: Advice → `moderate`, Watch and Act → `severe`,
Emergency Warning → `extreme`.

**Minimum alert level** is `All`, `Advice`, `Watch and Act` or
`Emergency Warning`. `All` also keeps the informational tiers below the
ladder, like planned burns and incidents with no warning.

**Include test messages** doesn't apply to Tasmania, which is always kept in
full, since TasALERT marks real smoke alerts `Test`.

**How alerts end.** No alert carries a real expiry, so an incident ends when
its feed withdraws it.

## GeoSphere

GeoSphere Austria (the former ZAMG) Warn API: wind, rain, snow, black ice,
thunderstorm, heat and cold warnings, per municipality. Locate by GPS or
tracker. The API resolves the point to its municipality, and the alert's
polygon is that municipality's outline. Warnings carry the impacts,
recommendations and forecaster's synopsis that the MeteoAlarm relay
compresses. A tracker crossing into the next municipality under the same
warning keeps the alert. A tracker outside Austria makes the entry unavailable
rather than reporting all clear.

**Language** is `de` (the source text) or `en` (GeoSphere's translation).

**Overlaps** [MeteoAlarm](#meteoalarm) Austria on every warning.

## TWC

The U.S. Tsunami Warning Centers (NTWC Palmer, PTWC Honolulu). Locate by
region: Alaska, BC and the U.S. West Coast; the U.S. East and Gulf coasts;
Hawaii; Guam and the Northern Marianas; American Samoa; Puerto Rico and the
U.S. Virgin Islands. There is no GPS mode: the bulletins name the threatened
coast in text and zone codes and carry no shape to test a point against.
PTWC's international threat messages are not covered yet.

A region follows two products: the warning product (Warning, Advisory, Watch,
ending in a Cancellation) and the information statement. Statements are
issued for large earthquakes that pose no threat to the region and come in
at `minor`, so a trigger set to Moderate or above skips them. A Watch upgraded
to an Advisory updates one alert.

Set the scan interval to 60 s: a tsunami bulletin can matter within minutes,
and a quiet poll is two requests answered `304 Not Modified`.

**How alerts end.** A Cancellation ends one. tsunami.gov holds only each
product's latest bulletin, so if a second event takes the slot before the
first ends, the first stays `stale` until its `expires`, 1 to 2.5 hours.

**Overlaps** [NWS](#nws) on the same coast.
