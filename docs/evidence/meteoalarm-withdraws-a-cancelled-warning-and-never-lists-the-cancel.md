# MeteoAlarm withdraws a cancelled warning and never lists the Cancel

| | |
| :-- | :-- |
| Supports | RFC §2.5 (the absence-ends branch), §1.4 requirement 8 |
| Source | The 38 MeteoAlarm country feeds, checked against the WIS2 stream that carries the same warnings as CAP messages |
| Sample | 168 hours on all 38 feeds, 13,310 identifiers; before it, 48 hours on six feeds |
| Observed | 2026-12-01 18:28Z to 2026-12-08 18:35Z (38 feeds); the six-feed run ended before 2026-12-01 |
| Reproduce | `tests/test_store_payload.py::test_meteoalarm_withdrawal_ends_a_warning_before_its_expires` pins the behavior on the shipped convention rows. The probe was a one-time capture and its script is not in the repo |

The feed was read at the integration's own cadence: a HEAD every 300 seconds
and a full download every 3 hours. Figures are from
[#468](https://github.com/seevee/cap_alerts/issues/468).

| 38 feeds, 168 h | Alerts | When they left the feed |
| :-- | --: | :-- |
| Cancelled on the stream | 1,787 | all after the Cancel: median 567 s, p10 417, p90 889, max 1,021 |
| Never cancelled | 3,519 | all more than 10 minutes after their `expires`, none early |
| Left, then listed again | 0 | |
| Cancel messages the feed listed | 0 of 13,310 identifiers | |

| Country | Cancels sent |
| :-- | --: |
| Slovakia | 677 |
| Poland | 548 |
| Austria | 442 |
| Croatia | 72 |
| Finland | 23 |
| Netherlands | 10 |
| United Kingdom | 5 |
| Hungary | 5 |
| Ukraine | 4 |
| Bulgaria | 1 |

| Six feeds, 48 h (SK, HR, FI, AT, BG, HU) | Alerts | When they left the feed |
| :-- | --: | :-- |
| Cancelled on the stream | 191 | all after the Cancel: median 494 s, p10 440, p90 695 |
| Never cancelled | 250 | all after their `expires`, none early |

The three MeteoAlarm rows declare `absence_policy=ABSENCE_ENDS`
(meteoalarm_conventions.py:792, 805, 831) since
[#497](https://github.com/seevee/cap_alerts/pull/497) and
[#503](https://github.com/seevee/cap_alerts/pull/503). No other shipped
source does.

## Reading

On this feed, leaving before `expires` meant cancelled, every time, and
nothing that left came back. The default rule would have read each of those
1,787 withdrawals as a gap and shown a cancelled warning until its published
expiry. So "absence is not termination" is a default, and a source's
measured contract can overrule it. The rule is declared per source for that
reason, and on evidence of this kind only.

## Caveats

- One week. A feed that drops a live warning for a cycle would now end it and
  create it again as a new incident. None did in 168 hours.
- The Netherlands' Cancel names its whole reference chain where every other
  country names one message. Each Cancel was judged by its newest listed
  reference. Counted per reference, the Netherlands shows 37 removals before
  the Cancel, each a superseded version that left when its Update arrived
  (#468).
- Absence is only observed on a full download. A HEAD that finds the feed
  unchanged replays the kept body, so nothing goes absent between downloads
  (#497).
- Finland was held on the retain policy until a merged run kept its id
  ([#496](https://github.com/seevee/cap_alerts/issues/496)). Two Finnish runs
  growing into one can still end the later run's id early, with the warning
  carrying on under the earlier id. Not seen in a capture (#503).
- The stream sees the Cancel itself, about eight minutes before a poll sees
  the warning go (#468). The reference implementation does not read the
  stream.
