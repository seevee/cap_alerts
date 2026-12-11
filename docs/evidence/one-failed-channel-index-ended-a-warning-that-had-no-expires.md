# One failed channel index ended a live warning that had no expires

| | |
| :-- | :-- |
| Supports | RFC §2.5 (the last branch of the absence algorithm), §1.4 requirement 8 |
| Source | The BBK / NINA provider in GPS and tracker scope, which reads five channel indexes per poll |
| Sample | A three-poll reproduction on `main`, not a live outage |
| Observed | 2026-11-29 ([#453](https://github.com/seevee/cap_alerts/issues/453)) |
| Reproduce | `.venv/bin/python -m pytest tests/test_bbk_provider.py -k "channel_index or stand_in or index"` |

Before the fix, with the MoWaS index answering, failing and answering again
(#453):

| Poll | Condition | Store holds | Events |
| :-- | :-- | :-- | :-- |
| 1 | all five indexes answer | 1 MoWaS warning | `incident_created` |
| 2 | the MoWaS index returns 503 | 0 | `incident_removed`, no reason |
| 3 | the index recovers | the same warning | `incident_created` |

A MoWaS warning carries no `expires` and the source declares no terminal
vocabulary, so its only exit is absence
([retention needs an exit](retention-needs-an-exit.md)). A failed index made
it absent.

After [#456](https://github.com/seevee/cap_alerts/pull/456) each index's last
good rows stand in for a read that fails, for up to 90 minutes
(`BBK_INDEX_STAND_IN_LIMIT`, const.py:567):

| Case | Result | Test in `tests/test_bbk_provider.py` |
| :-- | :-- | :-- |
| Index answers, fails, answers | The warning is held across all three polls | `test_a_failed_channel_index_does_not_end_its_warnings` |
| Index returns malformed JSON | Stood in for, as a failure | `test_a_malformed_channel_index_is_stood_in_for_too` |
| Warning withdrawn while its index is down | Still ends: its document redirects into `archive/` | `test_a_warning_withdrawn_while_its_index_is_down_still_ends` |
| A stood-in row runs past its `expiresDate` | Dropped | `test_a_stood_in_row_past_its_expiry_is_dropped` |
| Index answers with an empty list | Believed | `test_an_index_that_empties_is_believed` |
| Index still down at the limit | Its warnings go absent, as before | `test_the_stand_in_ends_at_its_limit` |
| All five indexes fail | The poll fails | `test_every_index_failing_raises_whatever_is_remembered` |

## Reading

The rule that lets absence end an alert with no other exit is only as good
as the observation. A poll that read four of five indexes did not observe
the fifth channel's warnings as gone, it did not observe them at all. The
provider has to tell the store the difference, and here it does so by
standing a bounded last-good read in for the part it could not see.

## Caveats

- No outage of a single channel has been captured. The table is a
  reproduction with a stubbed 503.
- The 90 minutes is the bound WMO's heavy index already used, not a
  measurement (const.py:563).
- A warning first listed while its index is down waits for the index.
- District entries read one dashboard URL and a failure there fails the
  poll, so they never had the problem.
- Warnings that carry `expires`, the DWD relay's, were kept and marked stale
  through the failed poll before the fix as well.
