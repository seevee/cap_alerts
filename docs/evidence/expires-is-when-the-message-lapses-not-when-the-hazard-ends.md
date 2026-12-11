# expires is when the message lapses, not when the hazard ends

| | |
| :-- | :-- |
| Supports | RFC §2.2 (the clock decides the terminal phase), §1.4 requirement 6 |
| Source | NWS `api.weather.gov/alerts/active`, and ECCC CAP documents on the MSC Datamart |
| Sample | NWS: one national snapshot of 482 alerts, then the active feed read every 5 minutes for 24 hours (288 polls). ECCC: the 34 documents of one day |
| Observed | 2026-11-16 (ECCC), 2026-11-17 04:52Z (NWS snapshot), 2026-12-01 19:10Z onward (NWS 24 h) |
| Reproduce | `tests/test_nws_expires_grace.py` pins the rule and the two latest follow-ups; `tests/test_eccc_provider.py::test_event_end_time_is_published_as_ends` reads a captured ECCC document. The feed captures were one-time and are not in the repo |

CAP 1.2 defines `expires` as the expiry of the message. Two national sources
publish a separate hazard end and let the two disagree.

| NWS, one snapshot, 2026-11-17 04:52Z ([#470](https://github.com/seevee/cap_alerts/issues/470)) | Alerts |
| :-- | --: |
| Active | 482 |
| Listed past their `expires` | 110 |
| Listed past their `ends` | 0 |
| of the 110: a newer unexpired alert of the same event on every zone | 86 |
| of the 110: covered by a newer alert of a different event (an upgrade) | 21 |
| of the 110: no cover at all | 3 |
| of the 110: marine | 108 |

| NWS, 24 h read every 5 minutes ([#474](https://github.com/seevee/cap_alerts/pull/474)) | |
| :-- | :-- |
| Latest follow-ups to land after their predecessor's `expires` | 202 minutes (a Dense Fog Advisory), 336 minutes (a Small Craft Advisory) |
| Alerts with no `ends` that left the feed exactly at `expires` | 189 |

The same capture replayed through the store, with three lengths of grace for
an alert the feed still lists (#474):

| Grace past `expires` | Removed then created again, same id | Shown past `expires`, average |
| :-- | --: | --: |
| None (0.9.0) | 8 | 0 |
| 60 minutes | 7 | about 8 |
| 6 hours | 4 | about 43 |

| ECCC, Datamart, 2026-11-16 ([#431](https://github.com/seevee/cap_alerts/pull/431)) | |
| :-- | :-- |
| Documents | 34 |
| Carry `layer:EC-MSC-SMC:1.1:Event_End_Time` | 26 |
| Without it | 8, all one-hour ending notices |
| A blizzard warning | `expires` 16:07Z, event end 02:00Z the next day |
| A freezing drizzle advisory | `expires` two hours after its event end |
| A statement | `expires` before its onset |

The fixture `tests/fixtures/eccc_cap_cam_1104140223_alert.xml` shows the same
on one document: `Event_End_Time` 22:15Z, `expires` 23:14:50Z.

What the reference implementation does with it:

| Source | `ends` | A listed alert retires at |
| :-- | :-- | :-- |
| NWS | the feed's own `ends` | `expires` plus six hours, never past `ends`; plain `expires` for a VTEC `CAN` or `UPG` (nws_conventions.py:288) |
| ECCC | `Event_End_Time`, since #431 | `expires` |
| Every other source | not set | `expires` |

An alert that has left the feed ends at its plain `expires` whatever the
source (`conventions.retirement_time`, `store._retain_on_absence`).

## Reading

Retiring an alert at `expires` reads a message clock as a hazard clock. On
NWS that fired `incident_removed` and then `incident_created` for one event
whenever an office's update landed after its predecessor lapsed. The fix is
a bounded hold for an alert the feed still vouches for, sized from the
longest lapse measured, and capped by the hazard end where one is published.
A model with one `end` field has to say which of the two times it carries.

## Caveats

- The six hours come from one 24 hour capture. A 72 hour capture followed
  from 2026-12-03 and is reported only through the replay on
  [#473](https://github.com/seevee/cap_alerts/issues/473).
- The replay modeled identity as VTEC event plus zones, because the capture
  kept trimmed records (#474).
- The grace does not cover an extension first listed a poll after the event
  ended. That happened once in four days of capture and was left alone
  (#473): holding every absent alert 15 minutes would delay 335 to 390
  normal endings a day.
- About 150 alerts in the December snapshots sat far past `expires`, up to
  78 hours, nearly all Alaska marine products, most with a newer alert on
  the same zone (#470). They are why the cutoff is not simply `ends`.
- ECCC still retires at `expires`. Whether a listed ECCC alert should
  outlive it when `ends` is later was left open in #431.
- What `expires` means on the other sources is summarized in
  [`frontend_hints.md`](../frontend_hints.md) and was not re-measured here.
