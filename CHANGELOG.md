# Changelog

## 0.9.1 (2026-12-05)

Released from `release/v0.9.x`, not main; all four fixes are on main too.

### Fixed
- Keep a listed alert live past expires until its follow-up (#474) (closes #470)
- Give an upgraded or cancelled product no grace past expires (#478)
- Read a reply record by record, page by page, to a size (#481)
- Keep an expires too late for the grace from failing the poll (#484) (closes #483)

## 0.9.0 (2026-12-03)

> [!IMPORTANT]
> **Backward-incompatible changes**
> - Home Assistant 2026.9.0 or newer is required. Installs on 2026.4 to 2026.8 stay on 0.8.x until core is upgraded.

### Added
- Publish the hazard end as ends and report it when it moves (#431)
- Drop Test and Exercise messages at ingest, opt-in to keep them (#439) (closes #438)
- Skip unchanged feeds with a HEAD check, share one read per country (#451) (closes #446)
- Read a CAP XML warning as the feed's own JSON entry (#455)

### Fixed
- Run the first fetch in the background at boot (#404) (#413) (closes #404)
- Send a derived token, not the installation UUID (#414) (closes #317)
- Map DWD SLIPPERINESS and BLACK_ICE groups to an icon (#415) (#416)
- Hold the boot fetch until a tracker or country entity resolves (#419)
- Read core 2026.11 log timestamps in startup_sample (#422)
- Share one index download and parse between entries (#420) (#421) (closes #420)
- Offer a quiet location's device in the target picker (#441) (closes #440)
- Let a failed channel index's last read stand in for it (#456) (closes #453)
- Drop the year from the VTEC identity key (#462)

### Changed
- Find zones through a grid of cells, not a scan of them all (#435)

### Documentation
- Say what a restart announces for an alert that changed (#417)
- Record the forecast-entity ruling and fix stale passages (#423)
- Say what a card can do with an action in §1.6 (#424)
- Make the abstraction the ask and the entity the reference binding (#425)
- Record the alertready stall and keep the legacy host in auto (#427) (#428)
- Trim the zone-scripts section and update the dataset figures (#433)
- Add 0.8.3, released from release/v0.8.x (#445)
- Add the editor steps for building a trigger automation (#447)
- Correct statements the code has moved past (#454)
- Point the availability decision at #467 (#469)
- Ship fixes on a patch lane, not with the next minor (#471)

### Internal
- Raise the core floor to 2026.9.0 and drop its shims (#412) (closes #397)
- Local zone resolver, dataset builder and parity check (#426)
- Load the zone dataset from a fixed path, known files only (#434)
- Fetch the zone dataset, verify it, then install it (#449)
- Ignore .env files (#460)
- Walk the WMO flow with a source on WMO's own bucket (#461)
- Accept TAS otherUrgent eventCode (#464) (#465)

## 0.8.3 (2026-11-21)

Released from `release/v0.8.x`, not main; both fixes are on main too.

### Fixed
- Offer a quiet location's device in the target picker (#441) (closes #440)
- Share one ECCC index download and parse between entries (#421) (closes #420)

## 0.8.2 (2026-11-15)

### Fixed
- Carry CAP references so an Update supersedes (#408)

### Documentation
- Recapture the hero on an English entry, with trigger icons (#407) (closes #395)

### Internal
- Accept MeteoAlarm awareness_type 14 (#409) (#410)

## 0.8.1 (2026-11-11)

### Fixed
- Catch defusedxml's own exceptions and bad NWS JSON (#376)
- Contain a body resp.text() cannot decode (#379)
- Skip a failed CAP body instead of surfacing a stand-in (#380) (closes #370)
- Parse the Atom feed and pre-filter its envelope off the loop (#381) (closes #373)
- Content-address geometry_ref so a changed polygon is a changed handle (#399) (closes #357)
- Give each trigger row its icon in the automation editor (#400) (closes #394)

### Documentation
- Install from the HACS default store (#390)
- Name the restart record the removal leaves behind (#393)
- Lead with the triggers and show the integration's own pages (#396)
- Name the other repository that ships the cap_alerts folder (#398)

### Internal
- Add the Marketplace category (#389)
- Accept WA Riverine Flood eventCode (#402) (#403)
- Wait for each poll to reach the cache, not a yield count (#406)

## 0.8.0 (2026-11-05)

> [!IMPORTANT]
> **Backward-incompatible changes**
> - Stamp the last change to the alert set, not every poll (#324)

### Added
- Describe the incident events and carry a context per cycle (#318)
- Revalidate the index feeds and read a heavy authority index less often (#319)
- Stamp the last change to the alert set, not every poll (#324) (closes #323)
- Ship the incident triggers for the automation editor (#327) (closes #280)
- Fire when an alert starts (#328) (closes #326)
- Read the authority feed first, back off the retired mirror (#333) (#338)
- Add a GeoSphere Austria provider (#300) (#340)
- Add a U.S. Tsunami Warning Centers provider (#298) (#343)
- Restore each live alert's lifecycle fields across a restart (#350) (#351)

### Fixed
- Give only the last-updated write the cycle's context (#320)
- Read a registry-path removal as removed, not cancelled (#322) (closes #321)
- Stop dating the NAAD repairs to a sunset that passed (#347)
- Hold boot events until Home Assistant has started (#365) (closes #361)
- Revalidate BBK documents and shield coalesced waiters (#367)
- Keep the tracker entity id out of the last failure (#387) (closes #386)

### Documentation
- Say where the poll time can actually be read (#329)
- Say how to tell two devices of one provider apart (#325) (#331)
- The drift probe runs daily (#336)
- Say the alertready gap closed and pelmorex outlived its sunset (#345)
- Say the reference implementation restores lifecycle fields, not content (#352)
- Record per-source re-issue identity, close out #116 (#353)
- Name the submission gate, a six-week soak past the custom-repo base (#354)
- Name the hybrid, state consumer invariants, stage the purge rule (#356)
- The entity binding, from core review, the docs and two origin PRs (#360)
- Paraphrase Discord sources and title pages by the question (#368)
- Startup time per entry across three boots (#382) (closes #358)
- Four answers outside review asked for, word count flat (#383) (closes #359)

### Internal
- Test against Home Assistant 2026.10.2 (#332)
- Accept TAS flood eventCode (#334) (#335)
- Watch the two surviving WMO mirror feeds, retire the lag check (#333) (#339)
- Test against Home Assistant 2026.10.4 (#342)
- Let provider_probe run every provider, with its rows (#346)
- Pre-alpha.3 cleanup, the ECCC sunset prose and four provider-layer nits (#348)
- Accept ECCC Previous_Colour and the live GeoSphere warnid (#363) (#364)
- Run providers through the shared caches across polls (#375) (closes #374)
- Record incident events on the loop, in bus order (#377)
- Add a charset probe for feed and CAP body decoding (#378)
- Accept WA Extreme Heat eventCode (#384) (#385)

## 0.7.1 (2026-10-19)

### Fixed
- Keep coordinates out of the last failure message (#314)

### Documentation
- Drop the skill references from AGENTS.md and the CLAUDE.md shim (#313)

### Internal
- Accept the BBK incidents path (#311) (#312)

## 0.7.0 (2026-10-13)

> [!IMPORTANT]
> **Backward-incompatible changes**
> - The vtec, vtec_office, vtec_phenomena, vtec_significance, vtec_action, vtec_tracking, event_code_nws, event_code_same, affected_zones, affected_zone_uris, replaced_by and replaced_at attributes are gone from alert entities. Read parameters, geocodes and references instead; incident_platform_version is "2.0".

### Added
- Mark alert entities with an incident device class (#286) (closes #277)
- Poll the authority's own feed beside the SWIC mirror (#210) (#303)

### Fixed
- Drop a document the host redirects into its archive (#295) (#296)

### Changed
- Keep the provider-neutral modules free of provider names (#291)
- Drop the NWS-only fields from CAPAlert (#293) (closes #292)

### Documentation
- A device-class trigger fires on escalation, not arrival (#287)
- RestoreEntity holds a removed alert for seven days (#288)
- Link DTekNO's HA Alert Card as a second card (#284)
- Add a Limits section on feed gaps and latency (#299)
- GeoSphere is the third core review to move alert bodies into an action (#301)

### Internal
- Accept the Nigeria mirror loss (#290) (#294)
- Accept WA Structure Fire eventCode (#306) (#307)

## 0.6.1 (2026-10-05)

### Fixed
- Stop recording geocodes, cut the area list before the text (#246) (closes #245)
- Read every value of a multi-value eventCode (#247)
- Re-validate known alerts after a restart instead of re-firing (#251) (closes #250)
- Fire incident_created once the alert's entity is registered (#253) (closes #249)
- Count only fetch-backed reconciliations toward boot grace (#254) (closes #252)
- Don't re-announce an ending on the first fetch after boot (#258) (closes #257)
- Load on the declared HACS floor, and test that floor (#261)
- Keep the floor pins out of Dependabot's reach (#264)
- Rank a tierless alert by its CAP severity under the floor (#265) (closes #242)

### Documentation
- Fix stale test path and event names (#256)
- Drop the do-not-circulate banner (#259)
- Link the RFC from the README, correct the url/web and timing hints (#266)
- Fourth claim-by-claim pass against the October tree (#268)
- Split the proposal from its evidence (#269)
- Replace the notes file with an evidence set, one page per finding (#270)
- Add a one-page summary of the proposal (#271)
- Fix stale RFC section pointers and two feed comments (#272)
- Add the sensor device-class binding to §1.5, with evidence (#273)
- Add the browser checks to the device-class page (#274)
- Measure registry churn per entry, and the tombstones it leaves (#275)
- Recommend the sensor device class first, the domain later (#276)
- Clear the last domain-first wording after the binding change (#278)
- Say the device class is not adopted yet, and test doc links (#279)

### Internal
- Accept the Senegal mirror lag (#248) (#255)
- Serialize provider-drift runs, cancel superseded PR runs (#263)
- Accept the India mirror loss (#282) (#283)

## 0.6.0 (2026-10-01)

### Added
- Add the BBK / NINA provider for Germany (#66) (#212)
- Add the Australian CAP-AU provider (#127) (#213)

### Fixed
- Keep a wrapped breaking description inside the callout (#209)
- Cover the #217 follow-ups: BBK all-clears, three icon needles (#220)
- Key incident-identified alerts on the product too (#218) (#221)
- Pin the clock in the MoWaS all-clear phase test (#225)
- Key Queensland warnings on the area, not the re-minted WARN-n (#233)

### Documentation
- Orient cold readers and hold AGENTS.md to its own wrap rule (#224)

### Internal
- Watch the WMO mirror against each source's own feed (#210) (#211)
- Accept the first AU and BBK vocabulary run (#217) (#219)
- Run mypy strict and ruff's curated default set (#226)
- Add Hypothesis property tests, catch defusedxml refusals (#227)
- Pin defusedxml to 0.7.1 (#228)
- Bump the test pins before the next alpha (#229)
- Accept WA Thunderstorm eventCode (#231) (#232)
- Accept four NSW incident types (#235) (#236)
- Judge a mirror only on files it has had a week (#238) (#239)
- Accept WA hazmat eventCode and the Cameroon mirror lag (#240) (#241)
- Require defusedxml>=0.7.1 instead of pinning it (#243)

## 0.5.1 (2026-09-18)

### Added
- Keep the last good geometry when a fetch fails (#204) (closes #203)

### Fixed
- Prefer the flood footprint over the country outline (#201) (closes #195)
- Give geometry fetches their own timeout and a poll deadline (#202) (closes #196)
- Budget the polygon store per entry and log evictions (#205) (closes #197)

### Documentation
- Restructure for HACS users, move dev material to CONTRIBUTING (#200)

### Internal
- Order groups, link closed issues, ship the PR body as notes (#208)

## 0.5.0 (2026-09-14)

### Added
- Prefill GPS fields from the HA home location (#128) (#159)
- Validate NWS GPS mode against /points/ at setup (#161)
- Add a back option to every menu (#140) (#162)
- Raise a repair for ECCC entries that lose NAAD coverage at the sunset (#163) (#165)
- Recover alerts missed during socket downtime from the NAAD repository (#164) (#167)
- Add a device-tracker mode to GDACS (#171) (#173)
- Revalidate the NAAD GeoRSS feed with conditional GET (#182)
- Add superseded_by to incident_removed for ECCC transitions (#191)

### Fixed
- Prefer an English <info> block as the alternate (#154) (#168)
- Match GPS mode on CAM threat polygons, not legacy zones (#176)
- Publish the CAM threat polygon as the alert geometry (#178) (#180)
- Follow CAP identifier lineage to dedupe reissued endings (#188)

### Documentation
- Record the payload bound and the #151 outcome (#169)

### Internal
- Add verify.sh, one command for every CI gate (#166)
- Add a feed vocabulary probe and its scheduled workflow (#174)
- Track only catalog-backed vocabulary in the feed probe (#179)
- Name the alerts behind each feed vocabulary drift (#184) (#186)
- Probe feed vocabulary daily, read NWS history, dedupe comments (#187)
- Bump test pins to HA 2026.9.0, ruff 0.16.6, mypy 2.3.1 (#193)
- Accept MeteoAlarm resource digest/size vocabulary (#198) (closes #194)

## 0.4.0 (2026-08-21)

### Added
- Break the alert count down by active vs upcoming (#104) (closes #99)
- Merge FMI warnings split at the window edge (#107) (closes #98)
- Say why an alert was removed, not just that it was (#113)
- Add the first non-weather CAP provider (#124)
- Add a config-entry diagnostics download (#143) (closes #134)
- One entry per scope, and validate it before creating (#144) (closes #130) (closes #131)

### Fixed
- Report an early ECCC ending as cancel, not expired (#103)
- Drop the scheme name from the region-code example (#105)
- Stop prereleases from rewriting the changelog (#111)
- Collapse re-issues of non-VTEC products into one entity (#115)
- Stop treating one missed poll as a cancellation (#121)
- Require an exit before retaining an expiry-less alert (#122)
- Fire incident_removed once per ending (#145) (#146) (closes #145)
- Bound the attribute payload the recorder stores (#150) (#153)
- Publish versioned geocode schemes under a canonical key (#156)

### Changed
- Move the MeteoFrance dialect into the table (#106)
- Give the GPS helpers one home (#125)
- Split the flow steps into a flows package (#139) (closes #135. The 1,642-line `config_flow.py` becomes a 182-line handler
plus one module per provider under `flows/`, with a `common.py` for what
two or more of them share. Pure move: no renamed steps, no behavior
change, and `strings.json` and `translations/` are untouched.

Not the `config_flow/` package the issue drew. Hassfest checks
`(integration.path / "config_flow.py").is_file()` and fails with "Config
flows need to be defined in the file config_flow.py", so a package of
that name can never validate. The steps go in a sibling package instead
and `config_flow.py` stays a file. Verified against the hassfest
container directly, not just reasoned about: 1 integration, 0 invalid.

Home Assistant registers one flow class per domain, so the split is by
mixin. Each module in `flows/` exports a mixin subclassing `ConfigFlow`
*without* a `domain=`, which is what keeps it out of HANDLERS, and
`config_flow.py` composes them into the one handler that claims the
domain. Step methods keep their names and bodies verbatim, so
`async_step_nws_zone` is still `async_step_nws_zone`, just in
`flows/nws.py` now.

Per-provider option fields move out as `options_schema(entry)` functions
behind an `_OPTIONS_SCHEMAS` dispatch dict. NWS is absent from it, which
is the same fall-through the old elif chain gave it. The save-side
handling in `async_step_init` stays put, since it reads whatever the
composed schema produced.

Verified as a move, not a rewrite. Old file and new modules agree on the
set of `async_step_*` names, `step_id=` literals, `menu_options` lists,
and error keys. The rendered options form was dumped per provider and
the key order is unchanged: shared fields, then the provider block, then
`exclude_marine`, then `geocode_prefixes`. 1051 tests pass, coverage
96.26% total, and the flow modules report 100%.

Tests that patched module globals had to be repointed, because patching
`config_flow` no longer reaches a step module's globals:
`fetch_wmo_sources` to `flows.wmo`, `fetch_regions_for_country` and
`_country_selector` to `flows.meteoalarm`, `_GPS_RE` to `flows.common`.
Same for the private-name imports.

Two tests read the flow's source off disk, the
`async_update_reload_and_abort` guard and the step-id scan. Both read
`config_flow.py` plus `flows/*.py` now, each with an added assert so a
rename fails loudly instead of scanning nothing and passing.

CI's config-flow coverage gate takes both paths in its `--include`, and
the file-structure trees, the add-a-provider steps, and the
`config_flow.py` references in docs/ follow the new layout)

### Documentation
- Reconcile the docs with the shipped tree (#118)
- Land the removal contract, the CORS bound, and the census (#119)
- Correct four claims the review falsified (#120)
- Separate the abstraction from its binding (#123)
- Re-check every shipped claim against the tree (#149) (closes #133)

### Internal
- Restore the GA-only headings (#112)
- Measure test coverage and gate on it (#136)
- Retire stub mode and import the integration once (#138) (closes #137. Every test file now imports through
`custom_components.cap_alerts.*`. Nothing loads a module a second time by
path, and nothing fabricates `homeassistant.*` or `cap_alerts.*` entries
in sys.modules. Net -1278 lines across 29 files, no test behavior)
- Add a live config flow walk (#141)
- Probe the NAAD stream against the GeoRSS index (#148)
- Sweep long-form text and payload sizes across providers (#152)

## 0.3.1 (2026-08-05)

### Fixed
- Classify MeteoAlarm on the awareness_type code (#101)

## 0.3.0 (2026-08-05)

### Added
- Add Simplified Chinese (zh-Hans) (#58)
- Merge MeteoFrance forecast days into one episode (#70)
- Select the CAP <info> block by language (#72)
- Filter alerts by area-code prefix (#74) (closes #73)
- Parse <circle> geometry and publish point locations (#84) (closes #27)

### Fixed
- Keep pip output out of generated release notes (#62)
- Drop MeteoFrance green no-warning markers (#68)
- Make high-volume sources fit inside the poll timeout (#75)
- Let the update listener own reload decisions (#77)
- Offer every region code of a multi-geocode area (#78) (closes #48)
- Stop offering each region once per feed language (#80)
- Close linear rings before emitting GeoJSON (#86) (closes #85)
- Reach Norwegian info blocks from HA's nb/nn locales (#90) (closes #79)
- Classify multilingual alerts on their English block (#93)

### Changed
- Harden language matching for bare primary subtags (#60)
- Derive geocode aliases from a raw-keyed container (#24) (#64)
- Centralize provider-specific rules in a table (#83)
- Share one CAP polygon parser (#87)
- Share the coordinate-ring builder with GeoRSS (#89)

### Documentation
- Meet the action-response argument in the incident RFC (#67)

### Internal
- Add locale parity guard and contributor policy (#63)
- Add MeteoAlarm France episode-merge sampler (#65)
- Add a live geometry conformance check (#92)

## 0.2.0 (2026-07-30)

### Added
- Surface CLC area geocode as geocode_clc (#19)
- Generalize device-tracker location to all providers (#20)
- Add opt-in exclude-marine-alerts option (#18) (#23)
- Resolve region schemes into a typed geocode container (#29) (closes #25)
- Stream NAAD alerts in real time, GeoRSS as backfill (#49)

### Fixed
- Reconcile prerelease version bump with commit history (#31)
- Activate venv before running tests and lint (#32)
- Use git-cliff CLI binary instead of python -m git_cliff (#33)
- Use git-cliff CLI binary and add release workflow
- Use --tag flag when regenerating changelog in release workflow
- Migrate feed to alertready.ca and rework province filter (#38) (#39)
- Stabilize MeteoFrance alert entity ids (#37) (#41)
- Pre-filter province mode by polygon bbox (#43)
- Guard against truncated NAAD feed downloads (#46)
- Honor ended area groups so alerts don't linger until expiry (#45) (#51)
- Union both NAAD hosts so no live alert is missed (#38) (#52)

### Documentation
- Add CONTRIBUTING.md with AI-assisted contribution policy (#21)
- Extend incident RFC with non-weather grounding and ECCC field findings (#57)

### Internal
- Bump actions/checkout from 6 to 7 in the actions group (#17)
- Add generated changelog and generalize agent guidance (#22)
- Regenerate changelog for v0.2.0-alpha.3
- Remove GitHub Actions publish workflow, add venv activation to publish.sh (#35)
- Bump actions/setup-python from 6 to 7 in the actions group (#50)
- Pre-0.2.0 docs, test pins, and HACS floor (#54)
- Refresh GitHub templates, dependabot pip coverage, agent docs (#55)

## 0.1.1 (2026-06-27)

### Fixed
- Check all polygons for gps coordinates (#15)

## 0.1.0 (2026-05-31)

### Added
- Initial CAP alerts integration
- Provider-aware severity, centralized lifecycle filtering, bilingual model
- Descriptive alert entity names and severity-based state
- Align alert entities with IncidentEntity RFC v1.0
- Externalize GeoJSON via geometry_ref + REST/WS endpoints
- Add warning-triangle + bell icon assets
- Align events and schema with incident RFC (#2)
- Add EUMETNET MeteoAlarm provider (#3)
- Decouple device.name from entry.title (#6)
- Fetch CAP XML body for full description, timestamps, and lifecycle (#7)
- WMO Severe Weather (SWIC) provider (#10)
- Add Singapore, Timor-Leste, and SE-Asia alt-language SWIC feeds (#11)

### Fixed
- Provide last_update_success_time for HA versions that lack it
- Register hydrated alert entities with the platform
- Point setup-python pip cache at requirements_test.txt
- Bump Python to 3.14 for HA 2026.4.x
- Declare http dependency
- Sort keys per hassfest convention
- Strip trailing separator from colour-warning event names (#8)
- Extract identifier string from reference objects (#9)
- Namespace geometry_ref by config entry (#14)

### Changed
- Move polygon cache to in-memory LRU (#1)

### Documentation
- Add README, architecture, and roadmap
- RFC for the incident integration domain (#4)
- Update RFC (#5)
- Rfc revision (#12)
- Revise incident RFC and fill in manifest repo links (#13)

### Internal
- Add pycache to gitignore, fix options flow deprecation
- Unlock test/typecheck jobs and clean lint/type debt
