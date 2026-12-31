# CAP Alerts

Weather and hazard alerts for Home Assistant, **one entity per active alert**.

Single-entity alert integrations pack every alert into one attribute blob and
run into Home Assistant's 16 KB attribute limit. CAP Alerts gives each alert
its own sensor. The state is a normalized severity, the attributes are the
alert's [CAP 1.2](https://docs.oasis-open.org/emergency/cap/v1.2/CAP-v1.2.html)
fields. An automation picks a location and a severity in the editor and fires
when an alert is issued, escalates, ends or comes into effect. The events
underneath are on the bus for anything else. Home Assistant 2026.9.0 or newer.

[![One entry's alert entities on its device page, the six CAP Alerts triggers in the automation editor, and one of them configured with a device as target and a severity floor](https://raw.githubusercontent.com/seevee/cap_alerts/main/docs/img/hero-adaptive.svg)](https://raw.githubusercontent.com/seevee/cap_alerts/main/docs/img/hero-light.webp)

*An entry's alert entities, the integration's triggers in the automation
editor, and one configured: a location as target, a severity as the floor. Home
Assistant's own pages, live alerts. For a card, see
[Cards and automations](#cards-and-automations).*

The point of the project is the model under the providers: one identity per
incident across re-issues, a lifecycle that does not trust feed presence,
bounded attributes, and triggers that read that lifecycle.
[`docs/rfc-summary.md`](docs/rfc-summary.md) is that design on one page.

## Providers

| Provider | Source | Coverage | Location modes |
|---|---|---|---|
| **NWS** | U.S. National Weather Service | United States | Zone ID (`ILZ014`, comma-separated allowed), GPS, tracker |
| **ECCC** | Environment and Climate Change Canada | Canada | Province code (`ON`), GPS, tracker |
| **MeteoAlarm** | EUMETNET European aggregator | About 37 national services | Country (`DE`), optional GPS filter or region picker |
| **WMO** | WMO Severe Weather Information Centre, plus each service's own feed | About 100 national services with no dedicated provider | Source ID (`mx-smn-es`), optional GPS filter |
| **GDACS** | Global Disaster Alert and Coordination System | Worldwide earthquakes, cyclones, floods, volcanoes, droughts, wildfires, tsunamis | Worldwide, GPS, tracker |
| **BBK** | German federal civil protection (NINA) | Germany: MoWaS, KATWARN, BIWAPP, LHP floods, DWD level 3+ | District (`09564`), GPS, tracker |
| **AU** | Australian state fire and emergency services | NSW, Queensland, Western Australia, Tasmania | State |
| **GeoSphere** | GeoSphere Austria Warn API | Austria, per municipality | GPS, tracker |
| **TWC** | U.S. Tsunami Warning Centers | U.S. and territory coasts, Alaska, BC | Region |

GPS and tracker modes keep only alerts whose area contains the point. AU and
TWC have no GPS mode, since most of their alerts carry no shape to test.
[`docs/providers.md`](docs/providers.md) has the details, every option, and
notes per source, including which pairs of providers show the same warning
twice.

GDACS, BBK, TWC and the Australian feeds carry non-weather hazards, which is
why the model is a CAP model rather than a weather model. New providers plug
in behind the same protocol, see
[Contributing](CONTRIBUTING.md#adding-a-provider).

## Limits

The integration shows what the feed publishes, and feeds have gaps. Two
sanctioned hosts of one national feed have been measured
[disagreeing about which alerts are live](docs/evidence/two-naad-hosts-disagree-on-live-alerts.md),
and NWS
[never publishes a cancellation](docs/evidence/nws-cancellations-never-reach-the-active-endpoint.md)
to the endpoint it serves active alerts from. The model is built around that:
an alert missing from one poll is kept and marked `stale` until its published
expiry, not dropped. One that publishes no expiry ends when the feed stops
listing it, and so does a MeteoAlarm warning, see [Events](#events). Either
way it can't show an alert the feed never carried.

Latency is the poll interval, 5 minutes by default, plus the feed's own delay
behind the issuing office. ECCC streaming is the one path that is not polled.
For a TWC entry, set the interval to 60 s.

Keep the official channel for your area as the primary warning. This is a
second one, and a way to automate on it.

## Installation

Requires Home Assistant 2026.9.0 or newer.

On Home Assistant 2026.4 to 2026.8, stay on 0.8.x. It keeps working and gets
no new features. A fix for a feed change that drops alerts may be backported
to it where that's practical. Upgrading Home Assistant is the way onto 0.9.

**HACS or the Marketplace.** Search for **CAP Alerts**, install it, and
restart Home Assistant. The Marketplace is the HACS default store, built in
from Home Assistant 2026.11.

[![Open CAP Alerts in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=seevee&repository=cap_alerts&category=integration)

[twcau/CAP-au-for-home-assistant](https://github.com/twcau/CAP-au-for-home-assistant)
ships the same `custom_components/cap_alerts/` folder, so the two cannot be
installed together. Logs that mention `xmltodict` or `parser.py` come from
that one.

**Manual.** Copy `custom_components/cap_alerts/` into your configuration's
`custom_components/` directory and restart.

## Setup

[![Add CAP Alerts](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=cap_alerts)

Settings → Devices & Services → **Add Integration** → *CAP Alerts*. Pick a
provider, then a location mode from the table above. One entry covers one
scope. Add another entry for a second zone, province or country.

- **Reconfigure** changes an entry's provider or location.
- **Options** changes its behavior: polling, language, filters.

Options are the scan interval (60–3600 s, default 300) and timeout (5–120 s,
default 30) on every provider, plus per-provider ones: language, ECCC
real-time streaming (on by default), feed source, GDACS event types, a minimum
alert level, marine exclusion, test messages, and area-code narrowing. See
[`docs/providers.md`](docs/providers.md#options).

## Entities

Every entry produces one device, named `CAP Alerts <PROVIDER>`, grouping:

| Entity | State | Notes |
|---|---|---|
| `sensor.cap_alerts_<provider>_cap_alert_<event>_<hash>` | `minor`, `moderate`, `severe`, `extreme` or `unknown` | One per active alert. Created and removed dynamically each poll. |
| `sensor.cap_alerts_<provider>_alert_count` | number of alerts | Attributes `active` and `upcoming` split the total on whether `onset` has passed. |
| `sensor.cap_alerts_<provider>_last_updated` | ISO timestamp | When the alert set last changed, not the last poll. Kept across a restart. |
| `button.cap_alerts_<provider>_refresh` | — | Fetch now, without waiting for the next poll. |
| `binary_sensor.cap_alerts_eccc_real_time_stream` | `on` / `off` | NAAD socket connected. ECCC with streaming on only. |

Everything but the alert entities is in the diagnostic category: the device
page lists it apart, and the auto-generated Overview leaves it out.

The device name is stable across reconfigures, so entity IDs do not drift.
Two entries of one provider show as two devices named alike, the trigger
target picker among them, so rename the device to tell them apart. The name
survives updates and reconfigures.

### Alert attributes

Attributes are a sparse dict of CAP fields: only populated fields appear.
Polygons are not attributes. Each alert carries a `geometry_ref` and a `bbox`,
and the GeoJSON comes from a REST or websocket call.
[`docs/frontend_hints.md`](docs/frontend_hints.md) is the reference for both.

### Entity IDs

Alert entities are sensors, so their IDs start with `sensor.`, never
`cap_alerts.`:

```
sensor.cap_alerts_nws_cap_alert_tornado_warning_1f0c6a62
       └── device ──┘ └──── event slug ───────┘ └─ hash ─┘
```

**Don't pattern-match on the entity ID.** The device prefix follows a rename
and the event slug follows the alert language. Discover alert entities by
device, or by the `incident_platform_version` attribute.

## Triggers

The automation editor lists six triggers, each for the alerts of a chosen
target: a location's device, which also covers alerts that don't exist yet, or
a single alert. One field, the severity, sets the lowest rung that fires; it
defaults to `severe`.

In the editor:

1. Settings → Automations & scenes → Automations, and create a new
   automation.
2. Add trigger, search for "alert", and pick one of the six, Alert issued for
   a notification on a new alert.
3. Add target, scroll to the devices, and pick the location's device, CAP
   Alerts NWS for an NWS entry.
4. Set the severity.
5. Add action, with whatever the alert should do, a notification through the
   companion app for one.

| Trigger | Fires on | With the severity at `severe` |
| :-- | :-- | :-- |
| Alert issued (`cap_alerts.incident_arrived`) | `incident_created` | a new alert at severe or extreme |
| Alert updated (`cap_alerts.incident_updated`) | `incident_updated`, any field | any revision of an alert at severe or extreme; `trigger.changed_fields` says what moved |
| Alert escalated (`cap_alerts.incident_escalated`) | `incident_updated` with the severity changed | an alert that rose to severe or extreme from below, so severe to extreme stays quiet |
| Alert downgraded (`cap_alerts.incident_downgraded`) | `incident_updated` with the severity changed | an alert that fell below severe from severe or extreme, so extreme to severe stays quiet |
| Alert ended (`cap_alerts.incident_ended`) | `incident_removed` | an alert at severe or extreme ending |
| Alert starts (`cap_alerts.incident_started`) | the alert's `onset`, offset before or after | an alert at severe or extreme coming into effect |

```yaml
triggers:
  - trigger: cap_alerts.incident_arrived
    target:
      device_id: <the location's device>
    options:
      threshold: severe
```

`any` sits under `minor`, so an alert with no published severity can still
fire. The event payload is on `trigger`, so `trigger.entity_id`,
`trigger.severity` and `trigger.previous_severity` are there for the action.
There is no "about to expire" trigger on purpose: CAP `expires` is the
message's validity, not the hazard's end.

An alert that changed while Home Assistant was down is announced a few
seconds after start, by the same rules as between two polls.
[`docs/events.md`](docs/events.md#the-triggers-read-these-events-issue-280)
has the rest.

## Events

Three event types fire on the Home Assistant bus:

| Event | When |
|---|---|
| `incident_created` | A new alert ID appears. |
| `incident_updated` | An alert's phase or another tracked field changed. |
| `incident_removed` | An alert reached a terminal phase, `cancel` or `expired`. |

`incident_removed` carries the terminal `phase` and, when the provider says
why, a `removal_reason` (`superseded` or `ended`). The three events also show
in Activity.

An alert that merely disappears from the feed is kept until its published
expiry, since feeds have been measured dropping live alerts. One with no
expiry ends on absence instead: every GDACS and Australian alert, BBK MoWaS
messages, and a few WMO authorities. MeteoAlarm feeds drop a cancelled
warning without listing the Cancel and drop nothing else early, so a
MeteoAlarm warning ends when it leaves the feed.

Full payload schema and semantics: [`docs/events.md`](docs/events.md).

### Keeping history

Ended alerts leave the entity registry, so the History dashboard shows them by
entity ID only. To keep a readable archive, forward `incident_removed`
somewhere, as
[`blueprints/cap_alerts_archive_incident_removed.yaml`](blueprints/cap_alerts_archive_incident_removed.yaml)
does.

## Cards and automations

One entity per alert with flat attributes means generic cards work without an
adapter: `auto-entities`, `flex-table-card`, markdown and template cards.
[`docs/frontend_hints.md`](docs/frontend_hints.md) has copy-paste snippets for
finding alert entities, reading severity, and fetching geometry.

The companion
[Weather Alerts Card](https://github.com/seevee/weather_alerts_card) renders
severity, progress bars, expandable details and an affected-area map.

[![Alerts rendered by the companion Weather Alerts Card](https://raw.githubusercontent.com/seevee/weather_alerts_card/main/img/hero-adaptive.svg)](https://github.com/seevee/weather_alerts_card)

[HA Alert Card](https://github.com/DTekNO/ha-alert-card) is a compact list
alternative. Its `device:` source follows the alert entities as they come and
go, and from 2026.10.3 it reads `web`, `severity_normalized` and `sent` with no
mapping:

```yaml
type: custom:ha-alert-card
sources:
  - device: <device id>
```

## Diagnostics

Settings → Devices & Services → CAP Alerts → ⋮ on the entry → **Download
diagnostics**. Attach it to a bug report instead of a debug log. It reports:

- provider, scope mode, and the upstream endpoints the next fetch will use
- when the last update succeeded, when one last failed, and with what error
- alert counts plus a per-alert lifecycle row, capped at 25 rows
- active filters and the resolved language
- which per-source convention row is in effect

GPS coordinates, the tracker entity, and the MeteoAlarm country source are
redacted everywhere they appear, including inside provider URLs and in the
last failure message. Alert text and geometry are omitted.

Alerts are public, so which alert an entry holds also says roughly where it is.
For an entry that uses GPS or a tracker, the file leaves out what names an alert:
its ID, entity ID, area codes and exact times. It still lists the kind and
severity of each alert, which can narrow the place to a region. In a public issue
about such an entry, leave out alert entity IDs and screenshots of the alert as
well.

## Removal

1. Settings → Devices & Services → **CAP Alerts** → ⋮ → Delete, once per
   entry. This removes the device, its diagnostic entities, and any active
   alert entities.
2. Uninstall via HACS, or delete `custom_components/cap_alerts/`.
3. Restart Home Assistant.

The only file the integration writes is `.storage/cap_alerts.<entry_id>`, the
per-entry restart record (lifecycle fields, no alert text), and deleting the
entry removes it. Recorder history for past alert entities ages out under your
`recorder` purge policy.

## Documentation

| Document | Covers |
|---|---|
| [`docs/providers.md`](docs/providers.md) | Location modes, every option, notes per provider |
| [`docs/frontend_hints.md`](docs/frontend_hints.md) | Attributes, finding entities, fetching geometry |
| [`docs/events.md`](docs/events.md) | Event payloads, lifecycle, triggers |
| [`docs/architecture.md`](docs/architecture.md) | Identity, provider mappings, design rationale |
| [`docs/rfc-summary.md`](docs/rfc-summary.md), [`rfc.md`](rfc.md) | The incident model as a Core integration, a design record |
| [`docs/evidence/`](docs/evidence/README.md) | One page per field finding, with how to reproduce it |
| [`docs/incident-test-coverage.md`](docs/incident-test-coverage.md) | What a core port would have to test |
| [`docs/roadmap.md`](docs/roadmap.md) | Planned work with no issue yet |
| [`docs/provider-watch.md`](docs/provider-watch.md) | Feed drift monitoring and the response playbook |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | Dev setup, test gates, adding a provider |
| [`CHANGELOG.md`](CHANGELOG.md) | Release history |

## License

[MIT](LICENSE).
