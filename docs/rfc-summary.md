# The `incident` RFC on one page

A summary of [`rfc.md`](../rfc.md), the design record of `cap_alerts`. It is
not planned for submission to the Home Assistant Architecture repository as
written: core has proposed its own `weather_warning` entity
([architecture#1539](https://github.com/home-assistant/architecture/discussions/1539)),
and [`roadmap.md`](roadmap.md#the-rfc-stays-a-design-record-its-findings-go-to-the-core-proposal)
says which findings go there. The RFC is the source of truth, and the
measurements stay there and in [`evidence/`](evidence/README.md).

## Packed alert sensors lose data as the situation gets worse

Home Assistant caps an entity's attributes at 16 KB. A sensor that packs every
active alert into its attributes grows with the alert count, and on overflow
the recorder keeps the state and silently drops the attributes (§1.1).
Providers also re-issue one alert under new ids, which splits its history
(§1.2), and no two integrations share a severity or identity vocabulary (§1.3).

## Two separable claims

**The abstraction.** Home Assistant needs a first-class incident, and §1.4
states what that takes without assuming a binding:

| # | Requirement | In one line |
| :-- | :-- | :-- |
| 1 | Normalized vocabulary | CAP fields are normalized once, centrally |
| 2 | Stable lifecycle identity | One incident, one identity across re-issues |
| 3 | Bounded footprint | Heavy payloads are referenced, not inlined |
| 4 | Concurrent multiplicity | Many incidents coexist without dropout |
| 5 | Restart survival | On HA-native persistence, without disk wear |
| 6 | Dynamic active set | Items leave on cancel or expiry |
| 7 | Automation surface | Triggers on arrival, update and termination |
| 8 | Tolerance of imperfect sources | One missed observation ends nothing |
| 9 | Ingest-mode neutrality | Holds for polling and for a pushed stream |
| 10 | Readable by a dashboard | A subscribed read path that cards can use |

The pattern core review currently prefers, a count entity plus an action that
returns the alert bodies, is a call each card makes for itself, not such a
path (§1.6).

**The binding.** The reference implementation runs one entity per active
incident, created and removed with it (§2). It is a `sensor` with an `incident`
device class, served by an `incident` system integration, and moves to its own
domain only on one of three named triggers (§5). State is the normalized
severity, three lifecycle events share one payload (§2.3), and geometry is
fetched on demand through a handle (§2.4). Absence is not termination: an
incident missing from the feed but still inside its published expiry is kept
and marked stale, unless the source declares that withdrawal ends it, as
MeteoAlarm's feeds do (§2.5). Entities inherit the recorder, the trigger editor and
the card ecosystem. The cost is batched registry churn, plus two records core
keeps of every removed entity (§2.5). The alternatives are an `incident` domain
from the start, a static entity pool and a dedicated registry, and the contract
ports unchanged to each. The entity binding is the one with measurements, not a
ranking: core's one ruling on entity count went against the entity (§1.5).

## What runs today, and the gap

The [`cap_alerts`](../README.md) custom integration implements everything in §2
except restart content restore, across weather, civil-protection and disaster
feeds (§4.1). It restores each incident's lifecycle fields from a per-entry
file, so offline expiry and re-validation are field-tested; content restore is
specified and not (§5).

## Where to argue with it

Test the requirements in §1.4 first, requirement 10 most of all, then the
binding. An issue on this repository is the place for either.
