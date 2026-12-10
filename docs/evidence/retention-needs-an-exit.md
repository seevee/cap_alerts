# Retaining an absent alert is only safe when something else can end it

| | |
| :-- | :-- |
| Supports | RFC §2.5 (the absence algorithm, last three branches) |
| Source | WMO SWIC CAP bodies across 113 authorities, and the convention table |
| Sample | 330 CAP documents, 510 `<info>` blocks ([#122](https://github.com/seevee/cap_alerts/pull/122)), re-checked live on two sources |
| Observed | 2026-08-08 or shortly before (#122), live check 2026-10-03, BBK archive redirect 2026-10-08 (#295) |
| Reproduce | `.venv/bin/python scripts/provider_probe.py wmo --source mo-smg-xx --json` and count `expires` keys; `tests/test_bbk_provider.py::test_documents_the_host_has_archived_are_withdrawn` for the BBK row |

The rule, copied from `rfc.md` §2.5:

```
if the provider signalled termination:    terminate (cancel; removal_reason where published)
elif now >= expires:                      terminate (expired)
elif the source declares absence-ends:    terminate (cancel)
elif expires is published:                retain, mark stale, record last_confirmed
elif the source can still end it:         retain, mark stale, record last_confirmed
else:                                     terminate (cancel)
```

What each shipped source can do, from
each provider's row in `custom_components/cap_alerts/providers/*_conventions.py`
and the provider docstrings:

| Source | Publishes `expires` | Terminal vocabulary | Termination lookup | How an absent alert ends |
| :-- | :-- | :-- | :-- | :-- |
| NWS | yes, 0 of 629 messages missing (#122) | CAP `msgType=Cancel` via the lookup | yes, `discovers_terminations=True` (nws_conventions.py:318) | at `expires`, or in the cycle the cancel lookup returns it |
| ECCC | yes, 0 of 144 blocks missing (#122) | `ended`, `cancelled`, `transitioned_out` (eccc_conventions.py:32) | no | at `expires`, or on a terminal `Alert_Location_Status` |
| MeteoAlarm | yes, 0 of 11,384 blocks missing (#122) | none declared (meteoalarm_conventions.py:787) | no | on absence (absence-ends branch, #468) |
| WMO | 20 of 510 blocks missing, 100% on Macao and Curaçao (#122) | none (wmo_conventions.py:32) | no | at `expires` when published, otherwise on absence (last branch) |
| GDACS | never (providers/gdacs.py:29) | none (gdacs_conventions.py:46) | no | on absence (last branch) |
| BBK / NINA | DWD relay yes, MoWaS none (providers/bbk.py:38) | none (bbk_conventions.py:134) | no | DWD at `expires`, MoWaS on absence (last branch), which the provider brings forward when the document 302s into `archive/` (providers/bbk.py:52) |
| Australian states | blanked, feed value is a regeneration TTL (providers/au.py:29) | none (au_conventions.py:136) | no | on absence (last branch) |
| GeoSphere Austria | yes, the warning's `end` (providers/geosphere.py:245) | none (geosphere_conventions.py:40) | no | at `expires` |
| U.S. Tsunami Warning Centers | yes, 1 to 2.5 h out (providers/twc.py:35) | `cancelled` (twc_conventions.py:27) | no | at `expires`, or on a `Tsunami Cancellation` bulletin |

The MeteoAlarm and MeteoFrance rows set `absence_policy=ABSENCE_ENDS`
(meteoalarm_conventions.py:792, 805) since #468, and FMI's (:831) since a
merged run keeps its id (#496). Every other row takes the default
(conventions.py:430).

| WMO authority (#122 sample) | `<info>` blocks | No `<expires>` |
| :-- | --: | --: |
| `mo-smg-xx` (Macao) | 72 | 72 |
| `cw-meteo-en` (Curaçao) | 25 | 25 |
| `hk-hko-xx` (Hong Kong) | 50 | 22 |
| `cn-cma-xx` (China) | 50 | 8 |
| All 113 authorities | 510 | 20 |

| Live probe, 2026-10-03 05:07Z | Alerts returned | With `expires` |
| :-- | --: | --: |
| `mo-smg-xx` | 498 | 0 |
| `cw-meteo-en` | 147 | 0 |

## Reading

An alert with no `expires` cannot be ended by time. Keeping it is safe only
if a terminal token or a termination lookup can still end it, and WMO has
neither. Before #122 an expiry-less WMO alert on Macao or Curaçao would have
stayed stale until Home Assistant restarted. The last branch terminates it on
absence instead, and the rule reads the source's capabilities from the
convention table rather than naming the senders. The three sources whose
incidents genuinely end by withdrawal reach the same branch. The declared
absence-ends branch is used by MeteoAlarm alone (#468), whose feeds withdraw a
cancelled warning without listing the Cancel.

## Caveats

- The 510-block sweep was run once for #122 and its documents were not
  committed. The per-authority counts are quoted from the PR body.
- The live probe reads the provider's `to_attributes()` output, which omits
  empty fields, so "0 with `expires`" means the key was absent on every alert.
- `cap:expires` in the RSS envelope was absent on 0 of 127 of those items
  (#122), so the envelope offers no fallback. Not re-measured here.
- The RSS mirror for `mo-smg-xx` returned HTTP 404 for 2 of its linked CAP
  bodies on the live run. Those two are not in the 498.
- A withdrawn MoWaS warning stays in the BBK index for hours after its
  document URL starts redirecting to an archive copy: 5 of 29 listed rows on
  2026-10-08 (#295), one run, not re-measured. MoWaS index rows carry no
  `expiresDate`, so the expiry filter cannot drop them; the provider treats
  the redirect as the withdrawal and the alert still ends by absence from the
  store's point of view.
