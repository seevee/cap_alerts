# Contributing

## Development setup

Test, lint and type-check pins live in `requirements_test.txt`, and CI runs
them from there. Mirror CI locally with a venv:

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements_test.txt

.venv/bin/python -m pytest tests -q --cov --cov-fail-under=98   # what CI runs
.venv/bin/python -m pytest tests/test_store_payload.py          # single file
.venv/bin/python -m pytest -k normalize                          # pattern

.venv/bin/ruff check custom_components/ tests/ scripts/
.venv/bin/ruff format --diff custom_components/ tests/ scripts/
.venv/bin/mypy custom_components/cap_alerts
```

The config flow is gated separately, at 100%:

```bash
.venv/bin/coverage report \
  --include='custom_components/cap_alerts/config_flow.py,custom_components/cap_alerts/flows/*' \
  --fail-under=100
```

Both coverage floors are ratchets: raise them as gaps close, never lower one
to make a PR pass. `scripts/verify.sh` runs every gate above in one go and
prints a single sha-anchored summary line; paste that line into the PR body.

Changing the config flow? Deploy to a running Home Assistant and walk it:

```bash
scripts/flow_walk.py                 # every menu, form, and options schema
scripts/flow_walk.py --skip-network  # omit the MeteoAlarm and WMO fetches
```

It drives the real dialog over the REST API and asserts each step's menu
options and form fields. Read-only: it never submits a step that would create
or update an entry, aborts every flow it opens, and checks the entry count is
unchanged. The tests cover the handler in-process, this covers it under HA's
loader. `scripts/verify.sh --flow` includes it.

## Code layout

The integration lives entirely under `custom_components/cap_alerts/` and
follows [HA custom component conventions](https://developers.home-assistant.io/docs/creating_integration_manifest).
[`AGENTS.md`](AGENTS.md) carries the annotated file tree and the per-poll data
flow; [`docs/architecture.md`](docs/architecture.md) carries the rationale
behind alert identity, normalization and each provider's field mapping.

When a change spans layers, follow the dependency order:
**model → providers → coordinator → sensor → config_flow → `__init__`**.

## Adding a provider

1. Implement the `AlertProvider` protocol in `providers/<name>.py`: an
   `async_fetch()` returning `list[CAPAlert]`, plus `async_validate_config()`
   for the scope the config flow collects.
2. Register it in `providers/__init__.py::get_provider()`.
3. Add `providers/<name>_conventions.py`: the `SourceConventions` row, the
   helpers it references, an `icon` classifier, and a `CONVENTIONS` mapping
   keyed `"<name>"` that the provider returns from its `conventions`
   property. Add the id to `PROVIDER_IDS`. The conventions test rejects a row
   that leaves alerts no way to end; `tests/test_neutral_layer.py` rejects a
   provider name anywhere in the shared modules.
4. Add a flow module in `flows/<name>.py` (a menu step plus one form per
   location mode) and mix it into `CAPAlertsFlowHandler` in `config_flow.py`.
5. Add the strings to `strings.json` and `translations/en.json`.
6. Add the provider's rows to `SETUP`, `RECONFIGURE` and `OPTIONS_SCHEMA` in
   `scripts/flow_walk.py`, and walk a deployed instance.
7. Keep severity and phase mapping out of the provider: a source's own
   severity signal is a `severity` hook on its row, and `normalize.py` is
   not edited.

## Workflow

`main` is protected; all changes go through PRs.

1. Branch from `main`: `feat/<slug>`, `fix/<slug>`, `chore/<slug>`.
2. Make changes; keep `pytest`, `ruff`, and `mypy` green.
3. Open a PR targeting `main`.

## Releases: features and fixes ship on separate lanes

A minor release (`0.10.0`) collects features through alphas, then an rc that
soaks for about 100 awake hours on the maintainer's boxes before GA. Any change
under `custom_components/` during that soak means a new rc. That cost is right
for a release full of features and wrong for a one-line fix, so fixes don't
wait on it.

- **Fixes go out as patches on the stable branch.** A fix to feed handling or
  the alert lifecycle merges to `main`, is cherry-picked to the current
  maintenance branch (`release/v0.9.x` today), and ships as the
  next patch. It does not wait for the next minor. While a minor is in its rc
  soak, the fix is held off `main` until the GA tag and ships as the first
  patch after it, unless the bug is a regression in that rc.
- **A targeted fix gets a short soak.** 24 to 48 hours on the always-on box,
  at least one clean restart and no new error types, provided all of these
  hold: it touches one provider or one rule, it has a test that fails without
  it, it was replayed against real captured feed data, and it adds no stored
  format, dependency or config-flow change. Anything else soaks like a minor.
- **Alphas stay short.** The rc is cut once the minor's planned features are
  merged, not after weeks of further alphas. Fixes found meanwhile take the
  patch lane, so stable users aren't kept waiting on features.

## Translations

User-facing strings live in `custom_components/cap_alerts/strings.json`, with the
English copy mirrored in `translations/en.json`. A PR that adds or renames a
user-facing string must update **both** — that pair is enforced by
`tests/test_translation_keys_in_sync.py` and will fail CI.

Other locales are best-effort and **never block a PR**. Home Assistant falls back
to English for any key a translation omits, so a lagging locale is cosmetic. When
a locale falls behind, the test suite emits a `TranslationDriftWarning` listing
the exact missing keys rather than failing:

```bash
pytest tests/test_translation_keys_in_sync.py   # missing keys appear in the warnings summary
```

Two things *are* enforced for every locale: the file must be valid JSON, and it
must not contain keys absent from `strings.json` (a stale key left behind by a
rename never renders, so it is dead weight).

New translations are welcome as standalone PRs — copy `translations/en.json` to
`translations/<code>.json` and translate the values, leaving the keys untouched.
Use the Home Assistant locale code (`zh-Hans`, `pt-BR`, `nb`, …). Existing locales
are listed in `.github/CODEOWNERS`; add yourself there so you are asked to review
future edits to your file.

## Commit Messages

Use conventional-style prefixes: `feat(scope):`, `fix:`, `docs:`, `refactor:`, `test:`, `chore:`.

## Changelog

`CHANGELOG.md` is **generated**, not hand-edited — do not edit it directly. It is
produced from the conventional commit history by [git-cliff](https://git-cliff.org/)
(config in `cliff.toml`, pinned in `requirements_test.txt`). `scripts/release.sh`
regenerates it on a GA release and leaves it untouched on a prerelease, since
the file only ever lists GA versions. To regenerate by hand, keep the same tag
filter or every past GA section splits into its alphas:

```bash
git cliff --config cliff.toml --tag-pattern '^v[0-9]+\.[0-9]+\.[0-9]+$' --output CHANGELOG.md
```

One exception: a patch released from a maintenance branch (0.8.3 from
`release/v0.8.x`, 0.9.1 from `release/v0.9.x`) is tagged off main, and
git-cliff only sees tags in main's history. Its section is added to main's
`CHANGELOG.md` by hand, and a regeneration drops it, so put it back after each
GA cut: `git show v0.8.3:CHANGELOG.md` and `git show v0.9.1:CHANGELOG.md` have
each branch's own copy.

Each entry is a commit subject, so a clean `type(scope): description` subject is
what lands. Three things in the commit reach the notes beyond the subject:

- A `Closes #N` footer appends `(closes #N)` to the line, which is the link a
  reporter looks for. Put the issue there rather than in the subject.
- A `!` after the type (`feat(store)!: …`) or a `BREAKING CHANGE:` footer lifts the
  commit into an `[!IMPORTANT]` callout at the top of the section.
- The type picks the group, in this order: `feat` → Added, `fix` → Fixed,
  `perf`/`refactor` → Changed, `docs` → Documentation, `chore`/`test` → Internal.
  `chore(release):` and bare `ci:` commits are skipped.

The same template renders two surfaces. `CHANGELOG.md` is the flat form with a
version heading per release. `CLIFF_SURFACE=release` (set by `scripts/release.sh`
and `scripts/publish.sh`) drops the heading, folds Documentation and Internal into a
collapsed block and adds a compare link; that is what a GitHub Release body looks
like. Preview the next release's notes with `scripts/release.sh --dry-run`.

The release surface ends with a **New Contributors** section whenever a PR in
the range is someone's first. git-cliff asks GitHub for that (`[remote.github]`
in `cliff.toml`); it works without a token, and the release scripts export
`gh auth token` to stay clear of the unauthenticated rate limit.

The release PR body is the release notes. `release.sh` seeds it with the generated
list; write the narrative above that list before merging, and `publish.sh` ships the
body verbatim. A body left untouched ships the freshly generated list alone.

`publish.sh` also attaches `cap_alerts.zip` to the release: the integration's
files at the zip root, archived from the tagged tree. `hacs.json` names that
asset (`zip_release` + `filename`), so HACS installs it instead of the source
archive. That is what makes installs visible: GitHub counts asset downloads
and never counts source archives. HACS reads `hacs.json` at the tag it installs,
so releases from before the asset existed still install the old way.

`publish.sh <version> --zone-data <file>` attaches a built NWS zone dataset
as a second asset, `cap_alerts.nws_zones.jsonl.gz`, beside the zip and never
inside it, so no install downloads it unasked. Pass it on the release that
first lists the file's SHA-256 in `KNOWN_ZONE_DATA`
(`providers/nws_zone_data.py`); the script refuses a file the tagged code does
not list. The change that adds the hash also adds that release's tag to
`ZONE_DATA_RELEASES` (`providers/nws_zone_release.py`), which is where an
install downloads it from, so the release has to stay. Build it with
`scripts/build_zone_dataset.py --tail-eps 0.02 --gzip` and run
`scripts/check_zone_dataset.py` on it first.

## AI-Assisted Contributions

AI coding assistants are welcome as tools, under two rules:

- **You own what you submit.** Review and understand AI-assisted code before opening a PR — you are fully responsible for it, including bugs, security issues, and licensing.
- **Disclose the tool — as a tool, not an author.** Note the assistant in a commit trailer using the Linux-kernel convention, e.g. `Assisted-by: Claude:claude-fable-5`. Do not credit an AI via `Co-authored-by:`; that trailer is reserved for human co-authors.
