# Frontend Hints

Copy-paste references for cards and automations consuming `cap_alerts`.

This page is the consumer contract: what an alert entity looks like, how to
find one, and how to get its polygon. For the event bus, see
[`events.md`](events.md); for why the model is shaped this way, see
[`architecture.md`](architecture.md).

Nothing here requires a bespoke adapter. One entity per alert plus a flat
attribute surface means generic cards (`auto-entities`, `flex-table-card`,
markdown/template cards) work without any integration-specific code.

---

## Entity model

A configured location produces one device carrying:

| Entity | State | Notes |
| :-- | :-- | :-- |
| `sensor.cap_alerts_<provider>_alert_count` | number of active alerts | Attributes `active` / `upcoming` split it on `onset`. For an NWS entry in local mode, the alerts that apply at the position. Diagnostic. |
| `sensor.cap_alerts_nws_nearby_alert_count` | number of alerts | NWS local mode only: the alerts within the entry's radius that do not apply at its position. Same attributes. Diagnostic. |
| `sensor.cap_alerts_nws_alert_count_within_radius` | number of alerts | NWS local mode only: both together, every alert the entry holds. Same attributes. Diagnostic. |
| `sensor.cap_alerts_<provider>_last_updated` | ISO timestamp | `device_class: timestamp`. Diagnostic. |
| `sensor.cap_alerts_<provider>_cap_alert_<event>_<hash>` | **normalized severity** | `device_class: incident`. One per active alert, created and removed each poll cycle. |
| `button.cap_alerts_<provider>_refresh` | — | Forces an off-cycle fetch. Diagnostic. |
| `binary_sensor.cap_alerts_eccc_real_time_stream` | NAAD socket state | ECCC-with-streaming only. Diagnostic. |

### The alert entity

The thing most cards get wrong on first attempt: **the state is the normalized
severity, not the headline.**

```yaml
state: severe            # extreme | severe | moderate | minor | unknown
name: Severe Thunderstorm Warning     # the CAP <event> string
icon: mdi:weather-lightning           # dispatched from event type
device_class: incident                # alert entities only
```

Entity ids follow `{device name}_cap_alert_{slugified event}_{8-char hash}` — for
example `sensor.cap_alerts_nws_cap_alert_severe_thunderstorm_warning_a1b2c3d4`.
The hash derives from the entity's `unique_id`
(`{entry_id}_{provider}_{alert_id}`) and disambiguates two concurrent alerts of
the same type. The device prefix is Home Assistant's, applied because these
entities set `has_entity_name`, so it follows the device name and changes when a
user renames the device.

**Do not parse the entity id.** The integration only suggests the object id, so
users can rename it, the device prefix moves with the device, and the event slug
changes with the alert language. Discover
entities by device or by attribute (see [Discovery](#discovery) below), and
read identity from the `id` attribute.

Alert entities are created and removed dynamically. A card must tolerate an
entity disappearing between renders — that is the normal end-of-alert path,
not an error.

---

## Attribute schema

`to_attributes()` is **sparse**: every empty string, `None`, and empty
collection is omitted rather than emitted as a null. Check for presence; do
not assume a key exists. Tuples serialize as JSON lists.

Seven keys are guaranteed on every alert entity. `id`, `provider`, and
`phase_changed` are always set on the model; `phase`, `severity_normalized`,
and `icon` are filled in by normalization, so they survive even a message that
arrived nearly empty; `incident_platform_version` is stamped on by the entity.
Everything else in the tables below may be absent.

The split is worth internalizing: those seven come from the integration, and
everything else comes from the feed. Feed completeness varies enormously
between authorities — `severity` itself is missing on MeteoAlarm, which
publishes awareness levels rather than CAP severity — so read anything outside
the guaranteed set defensively.

### Identity and lifecycle

| Attribute | Type | Notes |
| :-- | :-- | :-- |
| `id` | `str` | Stable lifecycle-aware hash. Survives Update/Cancel — this is the key to correlate across polls. Called `incident_id` on bus events. |
| `url` | `str` | The source document the alert was parsed from (CAP XML, NWS API JSON, Atom entry id, state feed). Machine-facing, and empty for MeteoAlarm. The human-facing page is `web`. |
| `identifier` | `str` | Raw CAP `<identifier>`. |
| `provider` | `str` | `nws` / `eccc` / `meteoalarm` / `wmo` / `gdacs` / `bbk` / `au` / `geosphere` / `twc`. |
| `phase` | `str` | Always present. `new` / `update` / `cancel` / `expired`. |
| `previous_phase` | `str` | Phase at the previous poll. |
| `phase_changed` | `bool` | Always present. `true` on first sighting or on a phase transition. |
| `lifecycle_status` | `str` | Provider-native termination vocabulary (ECCC `ended` / `cancelled` / `transitioned_out`, TWC `cancelled`). |
| `references` | `list[str]` | CAP `<references>` identifiers. |
| `stale` | `bool` | Present **only when true**. The latest poll did not see this alert, but it was kept rather than removed, because one missed observation is not proof an alert ended. Grey it out; do not treat it as gone. |
| `last_confirmed` | `str` | ISO timestamp of the last poll that did see it. Only present alongside `stale`. |
| `incident_platform_version` | `str` | Contract version (currently `"2.0"`). Branch on this, not on integration version. |

### Classification

| Attribute | Type | Notes |
| :-- | :-- | :-- |
| `event` | `str` | Free-text event name. Also the entity's display name. |
| `severity_normalized` | `str` | Always present. `extreme` / `severe` / `moderate` / `minor` / `unknown`. **Prefer this over `severity`** — it is normalized across providers. |
| `severity` | `str` | Raw CAP value, as received. Absent where severity is derived rather than transmitted (MeteoAlarm). |
| `msg_type`, `status`, `scope`, `category`, `urgency`, `certainty`, `response_type` | `str` | Raw CAP 1.2 values. |
| `icon` | `str` | Always present. mdi icon name, dispatched from event type. |

### Timing

| Attribute | Type | Notes |
| :-- | :-- | :-- |
| `sent`, `effective`, `onset`, `expires` | `str` | ISO 8601, as received. Only `sent` is always present. |
| `ends` | `str` | Present only when the provider distinguishes it from `expires`: NWS (`ends`) and ECCC (`Event_End_Time`). |

`expires` and `ends` are two clocks. `expires` is when the *message* lapses,
which is all CAP 1.2 defines. `ends` is when the *hazard* is forecast to end,
for the sources that say so separately. Neither order is guaranteed: ECCC
publishes bulletins that lapse a day before the event ends and bulletins that
outlive it by two hours. To draw an alert's end, take the later of the two.

Where there is no `ends`, `expires` is the only end on offer, and what it means
is the source's choice. Most issuers put the hazard's end in it (DWD, most of
MeteoAlarm); some put a fixed lifetime (MeteoAlarm Netherlands: `sent` plus 24
hours; the U.S. tsunami centers: `sent` plus one hour). An `expires` at or
before `onset` is not safe to read as "ends before it starts" *or* as "still
coming": MeteoAlarm Switzerland sends a superseded message that way,
Météo-France a zero-length marker. Show it as the feed sent it. The integration
retires an alert on `expires` either way, except an NWS alert the feed still
lists, which stays live up to six hours past `expires` while its follow-up is
on the way (capped at `ends`, and none for a VTEC `UPG` or `CAN`).

An alert with `onset` in the future is **upcoming**, not active — this is the
split the count sensor exposes. Cards showing a "now" view should honour it.

Beware the no-warning marker: some senders signal "no alert" with
`expires <= onset`. Test both `<` and `==`.

For a display time, fall back in order: `onset`, then `effective`, then
`sent`. The Australian feeds publish neither of the first two, and some WMO
authorities omit `expires` as well, so a card that reads only `onset` shows
nothing for them.

### Content

| Attribute | Type | Notes |
| :-- | :-- | :-- |
| `headline`, `description`, `instruction`, `note` | `str` | Primary-language content. |
| `web` | `str` | CAP `<web>`: the provider's human-facing page for this alert, when one is published. This is the link to show a user, not `url`. |
| `language` | `str` | BCP-47 of the primary content (e.g. `en-CA`). |
| `event_alt`, `headline_alt`, `description_alt`, `instruction_alt` | `str` | Alternate-language siblings, present for multilingual feeds. Past two languages the alternate is the English block when the primary isn't English, else the first other language in document order. |
| `language_alt` | `str` | BCP-47 of the alternate content. |

`event_alt` exists for classification, not display — `<event>` is CAP free
text, so a localized one matches no icon keyword.

### Geography

| Attribute | Type | Notes |
| :-- | :-- | :-- |
| `area_desc` | `str` | Human-readable affected areas, comma-joined. |
| `distance_km` | `float` | Kilometres from the entry's position to the nearest edge of the alert's area, to one decimal. `0.0` means the alert applies at the position. Present only where the provider places alerts against the position, which today is an NWS entry in local mode, and absent on an alert it could not place: treat that one as possibly at the position. On the live state, but declared unrecorded, so it is absent from history. The distances of a few alerts together give the position away, so leave them out of anything you share. |
| `bbox` | `list[float]` | `[min_lon, min_lat, max_lon, max_lat]`. Cheap enough to render before fetching the polygon. |
| `geometry_ref` | `str` | Handle for the full polygon. See [Geometry](#geometry). |
| `points` | `list[[lon, lat]]` | Point locations from zero-radius CAP `<circle>` elements. |
| `geocodes` | `dict[str, list[str]]` | Every area geocode the feed published, keyed by CAP `valueName`. The complete surface. See [Geocode keys](#geocode-keys). Present on the live state, but declared unrecorded, so it is absent from history (#245). |
| ~~`geocode_ugc`, `geocode_same`, `geocode_clc`, `geocode_sgc`~~ | — | **Removed.** They republished codes `geocodes` already carried — the geocode surface twice on every alert. Read the container and take every scheme, well-known or not. |
| ~~`affected_zones`, `affected_zone_uris`~~ | — | **Removed in 2.0.** The same codes as `geocodes["UGC"]` on every NWS alert, and the URIs were a fixed prefix on them. See [Stability](#stability). |
| `is_marine` | `bool` | Present **only when true**. Absence means "not marine". |

Full `geometry` is **never** an attribute — see below.

#### Geocode keys

Most schemes appear under the name the feed publishes: `UGC`, `SAME`, `EMMA_ID`, `NUTS3`,
and anything a source invents next. Read every key, don't allowlist.

Two schemes are the exception, because ECCC embeds a version number in their CAP
`valueName`. Those are rewritten to a stable short name before publication, so your key
does not change when the source bumps its version:

| CAP `valueName` in the feed | Attribute key |
| :-- | :-- |
| `layer:EC-MSC-SMC:<version>:CLC` | `CLC` |
| `profile:CAP-CP:Location:<version>` | `SGC` |

Key on `CLC` and `SGC`, never on the versioned string. If a feed ever publishes two
versions of the same scheme at once, their codes are unioned under the one key.

### Provider extras

| Attribute | Type | Notes |
| :-- | :-- | :-- |
| `sender`, `sender_name` | `str` | Issuing office. |
| `parameters` | `dict` | Provider `<parameter>` catch-all, plus whatever of its envelope a provider passes through under the source's own names: NWS puts `VTEC`, `NationalWeatherService` and `SAME` here (each a one-element list, as NWS publishes every parameter), ECCC its CAP-CP codes under their `valueName`. Shape varies by source — treat as untyped. Present on the live state, but declared unrecorded, so it is absent from history. |
| ~~`vtec`, `vtec_office`, `vtec_phenomena`, `vtec_significance`, `vtec_action`, `vtec_tracking`, `event_code_nws`, `event_code_same`, `replaced_by`, `replaced_at`~~ | — | **Removed in 2.0.** Read `parameters` and `references`. See [Stability](#stability). |
| `episode_days` | `list[dict]` | Per-day profile of a merged MeteoFrance episode, ordered by date. Keys: `date`, `onset`, `expires`, `severity`, `awareness_level`, `event`, `headline`, `area_desc`. |
| `segments` | `list[dict]` | Each segment of a multi-segment NWS product, in zone order (issue #463). The alert's own `headline`, `description`, `instruction` and `ends` are one segment's, whole: the nearest to the entry's position, and the last to end among those equally near. This is where the other segments' text is. Keys, each omitted when empty: `identifier`, `area_desc`, `geocodes`, `onset`, `expires`, `ends`, `headline`, `description`, `instruction`, and `distance_km` (kilometres from the position, `0.0` where the segment applies there) on an entry that places alerts itself. Absent on a single-segment alert and on every other provider. Present on the live state, but declared unrecorded, so it is absent from history. |

### Oversized alerts

Home Assistant's recorder drops a state's attributes wholesale once they
serialize past 16 KB, so an alert that would overflow is trimmed before it is
published. Rare — nothing in a 443-alert live sweep of NWS and ECCC needed it,
and the one alert since that did was a frost advisory covering 291 areas
(#245) — but the consequences are visible to a card, so read them defensively:

1. `description_alt`, then `instruction_alt`, then `area_desc`, then
   `description`, then `instruction` are truncated (trailing `…`) or dropped,
   in that order. The alternate language pays before the primary, the area
   list pays before the primary text, and the instruction outlives the
   description within a language. A cut `area_desc` ends on a whole name,
   then the `…`, so splitting it on `, ` yields only names the feed sent.

The ladder is text only. `geocodes`, `parameters`, `segments` and
`distance_km` never count: they are unrecorded, so the recorder neither
measures nor stores them, and the trim never touches them.

The trim is display-side only: the integration keeps the full text internally,
so `changed_fields` on the event bus never reports a truncation as a reword.

---

## Geometry

Polygons are held out of band. They routinely exceed Home Assistant's 16 KB
attribute limit — the exact problem this integration exists to avoid — so
`to_attributes()` omits `geometry` unconditionally and publishes a
`geometry_ref` handle instead.

Render `bbox` immediately, then fetch the polygon lazily when the alert is
actually on screen.

### Websocket (preferred for live cards)

```ts
const result = await hass.connection.sendMessagePromise({
  type: "cap_alerts/geometry",
  geometry_ref: attrs.geometry_ref,
});
// result = { type: "FeatureCollection", features: [ { type: "Feature", geometry, properties: { ref } } ] }
```

Unknown refs send an error frame (`not_found`).

### REST

```sh
curl -H "Authorization: Bearer $HA_TOKEN" \
     "http://homeassistant.local:8123/api/cap_alerts/geometry/01JABCDEF:nws:3f9c1a2b7d04:9a41c2e0"
```

Returns the same `FeatureCollection`; 404 for unknown refs.

### REST, every shape of one entry

```sh
curl -H "Authorization: Bearer $HA_TOKEN" \
     "http://homeassistant.local:8123/api/cap_alerts/geometry/entry/01JABCDEF"
```

One `FeatureCollection` with a feature for each live alert of that config
entry that has a shape, points included. The entry id is the `config_entry`
value in the address of the entry's page under Settings, Devices & services.

| Member | Value |
| --- | --- |
| `id` | The alert id. Stable while the alert lives, also when its shape changes. |
| `geometry` | The alert's GeoJSON shape, as the per-ref endpoint returns it. |
| `properties` | `provider`, `event`, `headline`, `severity`, `severity_normalized`, `onset`, `expires`, `entity_id`, each omitted when empty, plus the source's own parameters, flat. No style properties. |

Coloring is the map's. `severity_normalized` is the one scale every provider
shares, and `event` serves a map colored by hazard. A source's own scheme
reads the source's own parameter: each entry of the entity's `parameters`
attribute that has a single value is a property of the feature under the same
name, so `layer:EC-MSC-SMC:1.1:Colour` for ECCC, `alertlevel` for GDACS,
`AlertLevel` for the Australian states, `awareness_level` for MeteoAlarm. A
one-element list, which is how NWS publishes every parameter, is its one
value. A parameter with several values or a structure is not copied; read the
entity for those. The value is the source's, in the entry's language: ECCC's
colour is `jaune` on a French entry.

The response carries an `ETag`. Send it back as `If-None-Match` and an
unchanged entry answers 304 with no body. 404 for an entry that is unknown,
not ours, or not loaded. The URL never redirects.

Two features of a real response, `Content-Type: application/geo+json`, from an
Australian (NSW) entry on 2026-12-10: a grass fire published as a point and a
vehicle fire published as a polygon, each whole. Neither carries `onset` or
`expires`, since these two alerts have none; where an alert does, both are ISO
8601 strings. An entry whose source publishes no shapes, such as MeteoAlarm
Slovakia, answers with an empty `features` list rather than 404.

```json
{
  "type": "FeatureCollection",
  "features": [
    {
      "type": "Feature",
      "id": "2e4859cee8bb",
      "geometry": {
        "type": "Point",
        "coordinates": [149.83168, -29.4722399999999]
      },
      "properties": {
        "FuelType": "Forest",
        "Location": "Moree Plains",
        "FireDangerClass": "1",
        "Status": "Being controlled",
        "Fireground": "0 ha",
        "ControlAuthority": "Fire and Rescue NSW",
        "AlertLevel": "Advice",
        "CouncilArea": "Moree Plains",
        "IncidentName": "Alice St, Moree",
        "IncidentType": "Grass Fire",
        "IncidentFullType": "Grass",
        "IsFire": "Yes",
        "provider": "au",
        "event": "Grass Fire",
        "headline": "Alice St, Moree",
        "severity": "Moderate",
        "severity_normalized": "moderate",
        "entity_id": "sensor.alerts_cap_alerts_au_cap_alert_grass_fire_23280eae"
      }
    },
    {
      "type": "Feature",
      "id": "3900e2dbed93",
      "geometry": {
        "type": "Polygon",
        "coordinates": [
          [
            [146.632528477, -35.846928251],
            [146.635390492, -35.84445837],
            [146.63538383, -35.8444536119999],
            [146.63693048, -35.844072898],
            [146.637620524, -35.8442870489999],
            [146.636192848, -35.847451733],
            [146.633789591, -35.8481655699999],
            [146.63326611, -35.8481893649999],
            [146.632528477, -35.846928251]
          ]
        ]
      },
      "properties": {
        "FuelType": "Forest",
        "Location": "Greater Hume",
        "FireDangerClass": "1",
        "Status": "Under control",
        "Fireground": "11 ha",
        "ControlAuthority": "Rural Fire Service",
        "AlertLevel": "Not Applicable",
        "CouncilArea": "Greater Hume",
        "IncidentName": "HOWLONG-GOOMBARGANA RD, BROCKLESBY",
        "IncidentType": "Vehicle/Equipment Fire",
        "IncidentFullType": "FarmMachineryFire",
        "IsFire": "Yes",
        "provider": "au",
        "event": "Other Non-Urgent Alerts",
        "headline": "HOWLONG-GOOMBARGANA RD, BROCKLESBY",
        "severity": "Minor",
        "severity_normalized": "minor",
        "entity_id": "sensor.alerts_cap_alerts_au_cap_alert_other_non_urgent_alerts_fadceb2e"
      }
    }
  ]
}
```

Refs are shaped `{entry_id}:{provider}:{alert_id}:{shape_hash}` — namespaced
by config entry because the geometry store is a process-wide singleton, so two
entries on the same provider would otherwise mint colliding refs. Treat the
whole string as opaque and pass it through unparsed. The last segment is a
hash of the shape (#357), so a ref never changes what it points at.

Refs are purged when the alert leaves the active set, so a stale ref 404s
rather than returning someone else's polygon. Treat 404 as "this alert is
gone" and drop the layer.

Not every alert has geometry. Zone-based alerts — the majority of the NWS
feed — carry `geocodes["UGC"]` and no polygon at all. Fall back to `bbox`, or
resolve zone shapes yourself from the provider.

---

## Discovery

### auto-entities

One entity per alert means no adapter is needed:

```yaml
type: custom:auto-entities
card:
  type: entities
  title: Active weather alerts
filter:
  include:
    - integration: cap_alerts
      attributes:
        severity_normalized: severe
  exclude:
    - attributes:
        is_marine: true
sort:
  method: state
```

### Template

```jinja
{% set alerts = states.sensor
     | selectattr('attributes.incident_platform_version', 'defined')
     | selectattr('attributes.phase', 'in', ['new', 'update'])
     | list %}
{{ alerts | map(attribute='attributes.event') | join(', ') }}
```

Selecting on `incident_platform_version` is the cheapest reliable test for
"this is a cap_alerts alert entity" — the diagnostic sensors do not carry it.

### Device class

Alert entities also carry `device_class: incident`, which is the route for
anything that filters before it reads attributes: an entity selector, a
target picker, a trigger.

```yaml
selector:
  entity:
    filter:
      domain: sensor
      device_class: incident
```

In a template, `selectattr('attributes.device_class', 'eq', 'incident')` does
the same. The class is not specific to this integration, so another
integration's incident sensors would match too. `incident_platform_version`
stays the test for "this entity follows the attribute contract on this page".
Home Assistant tolerates a device class it doesn't know and does not
translate its states, so the state shows as the raw severity token.

### Count sensor

For a badge or a conditional card, read the count sensor rather than
enumerating entities:

```yaml
type: conditional
conditions:
  - entity: sensor.cap_alerts_nws_alert_count
    state_not: "0"
card:
  type: custom:your-card
```

Its `active` / `upcoming` attributes split the total on `onset`, so a card can
show "2 now, 1 later" without walking every entity.

An NWS entry in local mode can hold alerts from a radius around its position.
There `alert_count` keeps to the alerts that apply at the position, so a badge
on it means what it did. `nearby_alert_count` counts the rest,
`alert_count_within_radius` the whole, and each alert says how far away it is
in `distance_km`.

---

## Events

The integration fires `incident_created`, `incident_updated`, and
`incident_removed` on the HA event bus. A card wanting push updates rather
than polling entity state should subscribe to those.

Full payload schema, terminal-phase semantics, and `removal_reason` are
documented in [`events.md`](events.md).

---

## Stability

`incident_platform_version` is the contract version. Within a major version:

- Attributes are added, never renamed or removed. A single oversized alert can
  still arrive missing keys it would otherwise carry (see
  [Oversized alerts](#oversized-alerts)) — that is sparseness on one state, not
  a change to the schema.

**2.0** removed the attributes only NWS ever set (issue #292). The model is
CAP plus normalization metadata; one provider's envelope lives in
`parameters`, where every other provider's already did. The values are still
on the wire:

| Removed attribute | Read instead |
| :-- | :-- |
| `vtec` | `parameters["VTEC"]` (a one-element list) |
| `vtec_office`, `vtec_phenomena`, `vtec_significance`, `vtec_action`, `vtec_tracking` | parse `parameters["VTEC"][0]`: `/O.NEW.KOKX.SV.W.0042.…/` is action, office, phenomena, significance, tracking number |
| `event_code_nws` | `parameters["NationalWeatherService"][0]` |
| `event_code_same` | `parameters["SAME"][0]` |
| `affected_zones` | `geocodes["UGC"]`, the same codes on every NWS alert |
| `affected_zone_uris` | `https://api.weather.gov/zones/<type>/` plus the code; nothing read it |
| `replaced_by`, `replaced_at` | `references`, which carries supersession for every provider |

`parameters` is unrecorded, so a template that read `vtec_significance` off
*history* has no equivalent; off the live state it is the parse above.

Both changes to the surface before that predate the first stable release, and
the marker stayed at `1.0` through them because the promise above binds from
the stable release onward, not across the alphas:

- The `geocode_*` aliases came off during the 0.x alpha line, because they
  republished codes `geocodes` already carried on every alert. Read `geocodes`,
  which has carried every scheme since it landed.
- ECCC's two versioned scheme keys inside `geocodes` became `CLC` and `SGC` in
  the same line. That one exists so the *next* version bump is not a third
  change to the surface. See [Geocode keys](#geocode-keys).
- `severity_normalized`, `phase`, and `id` keep their value vocabularies.
- The `geometry_ref` → `FeatureCollection` shape is stable across both the WS
  command and the REST view.

Sparseness is part of the contract, not an implementation detail: a card that
assumes a key exists will break on the next provider, because feed
completeness varies enormously between sources. Guard every read.
