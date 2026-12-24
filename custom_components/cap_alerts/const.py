"""Constants for the CAP Alerts integration."""

from __future__ import annotations

import hashlib
from datetime import timedelta

DOMAIN = "cap_alerts"
PLATFORMS = ["binary_sensor", "button", "sensor"]

# RFC §2.6 — bumped on breaking attribute/event payload changes. 2.0 removed
# the NWS envelope fields from the attribute surface (issue #292).
PLATFORM_VERSION = "2.0"

# RFC §1.5: the sensor device class that marks a per-alert entity, so selectors
# and triggers can target ``domain: sensor, device_class: incident``.
INCIDENT_DEVICE_CLASS = "incident"

# RFC §2.3 event names — forward-compatible with an upstream `incident.*` domain.
EVENT_INCIDENT_CREATED = "incident_created"
EVENT_INCIDENT_UPDATED = "incident_updated"
EVENT_INCIDENT_REMOVED = "incident_removed"

# Provider-neutral reasons an alert went away, published as ``removal_reason``
# on ``incident_removed`` (a project extension to the RFC §2.3 payload; schema
# in docs/events.md). Sources declare which of their own lifecycle tokens map
# to which reason via ``conventions.SourceConventions.lifecycle_removal_reasons``;
# a source that publishes no such signal emits no key at all.
REMOVAL_REASON_SUPERSEDED = "superseded"
REMOVAL_REASON_ENDED = "ended"

# User-Agent for API requests. {0} is the per-install token ``user_agent_for``
# derives from the HA instance ID, never the ID itself (issue #317). The URL is
# the contact a provider can follow back to this project.
USER_AGENT = "HomeAssistant-CAPAlerts/{0} (+https://github.com/seevee/cap_alerts)"

# Hashed in front of the instance ID. It sits in a public repository, so it is
# not a secret and hides nothing from someone who already holds the ID. What it
# gives is domain separation: this project's token differs from any other
# project's hash of the same ID. The one-way direction, token to ID, comes from
# SHA-256 alone.
USER_AGENT_TOKEN_SALT = f"{DOMAIN}:"
USER_AGENT_TOKEN_LENGTH = 12


def user_agent_for(instance_id: str) -> str:
    """The User-Agent one installation sends: stable per install, not its ID.

    The token stays per-install on purpose, so a provider can still tell one
    misbehaving installation from the rest and block only that one.
    """
    digest = hashlib.sha256(f"{USER_AGENT_TOKEN_SALT}{instance_id}".encode())
    return USER_AGENT.format(digest.hexdigest()[:USER_AGENT_TOKEN_LENGTH])


# Home Assistant's two "no home set" sentinels, for GPS prefill (issue #128).
#
# There are two because the value can go unset in two places. ``core_config.py``
# initializes ``latitude``/``longitude`` to ``0``, and the onboarding map centers
# on Amsterdam when a user skips the location step — so a bare falsy check misses
# the second and prefills coordinates the user never chose. Core hits this too:
# ``homeassistant.components.met.config_flow`` guards on exactly this pair.
# Duplicated rather than imported, since depending on another integration for two
# floats would make ``met`` a dependency of our config flow.
HA_ONBOARDING_LATITUDE = 52.3731339
HA_ONBOARDING_LONGITUDE = 4.8903147

# Config keys
CONF_PROVIDER = "provider"
CONF_SOURCE_ID = "source_id"
CONF_ZONE_ID = "zone_id"
CONF_GPS_LOC = "gps_loc"
CONF_TRACKER_ENTITY = "tracker_entity"
CONF_PROVINCE = "province"
CONF_COUNTRY = "country"
CONF_COUNTRY_ENTITY = "country_entity"
CONF_COUNTRY_ATTRIBUTE = "country_attribute"
CONF_REGIONS = "regions"
CONF_REGION_LABELS = "region_labels"
CONF_GEOCODE_PREFIXES = "geocode_prefixes"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_TIMEOUT = "timeout"
CONF_LANGUAGE = "language"
CONF_EXCLUDE_MARINE = "exclude_marine"
# Off by default: Test and Exercise messages are dropped at ingest (#438).
CONF_INCLUDE_TEST_MESSAGES = "include_test_messages"
CONF_STREAMING = "streaming"
CONF_FEED_SOURCE = "feed_source"
CONF_ALERT_LEVEL = "alert_level"
CONF_GDACS_EVENT_TYPES = "gdacs_event_types"
# NWS local mode (#316): a GPS or tracker entry asks NWS about zones around
# an offset position and places each alert here, so the coordinates are never
# sent. The radius is how far from the position an alert may be and still be
# delivered. At 0, the default, the entry holds the alerts that apply at the
# position and no others, which is what ``point=`` returns; a distance adds
# the alerts nearby. It has no upper limit. The hysteresis is how far a
# tracker may move, as a percentage of the radius, before the request is
# recalculated.
CONF_LOCAL_ZONES = "local_zones"
CONF_RADIUS_KM = "radius_km"
CONF_HYSTERESIS_PCT = "hysteresis_pct"
# Whether lock records are remembered beyond those in force and those seeded
# on fixed places. On by default: each record remembered is a place whose
# offset is not drawn again. The records are shared by every entry in local
# mode, so they are remembered unless every tracker entry has this off.
CONF_REMEMBER_LOCKS = "remember_locks"
DEFAULT_RADIUS_KM = 0.0
DEFAULT_HYSTERESIS_PCT = 50.0

# Defaults
DEFAULT_SCAN_INTERVAL = 300  # seconds
DEFAULT_TIMEOUT = 30  # seconds

# Ceiling on a scope-validation request made from the config flow (issue #131).
# Deliberately well under DEFAULT_TIMEOUT: the coordinator can afford to wait
# out a slow feed because nobody is watching, while a setup form that hangs for
# 30 s is its own failure mode. A check that overruns degrades to
# ``cannot_connect`` and re-renders the form, so the cost of being wrong here
# is one retry, not a blocked setup.
CONFIG_FLOW_TIMEOUT = 10  # seconds

# ECCC GeoRSS feed source (ECCC options flow only). "auto" fetches both NAAD
# hosts and unions their entries deduplicated by CAP OID. It was added because
# rss.alertready.ca persistently omitted live Actual alerts that
# rss.naad-adna.pelmorex.com carried (issue #38), while the legacy pelmorex host
# keeps a shorter (~13.5 h) window. The alertready gap closed on 2026-10-02: of
# 2,447 samples from then to 2026-10-27, five alerts were missing from it, each
# for one sample only. So the union now guards against a regression rather
# than covering a known gap, and the regression has happened once: on
# 2026-11-06, 13:07Z to 18:07Z, alertready answered 200 but took no new alerts.
# 27 Actual/Public alerts (three Severe) were on the legacy host alone until it
# caught up at 18:22Z (issue #427). Both hosts stay in "auto" for as long as the
# legacy one serves. The named values ("alertready" / "pelmorex") pin a
# single host as an escape hatch. An absent option means "auto" so existing
# entries need no reconfiguring. Pelmorex announced its host's sunset for ~late
# Sept 2026 and it still served on 2026-11-16; removing it is a cleanup task,
# not an outage (a failing host is skipped as long as the other succeeds).
DEFAULT_FEED_SOURCE = "auto"

# ECCC/NAAD real-time streaming feed. The NAADS 2.0 LMD User Guide documents the
# TCP streaming feed — not the auxiliary GeoRSS feed — as the correct channel for
# 24/7 automated systems. streaming.alertready.ca:8443 is the surviving-domain TLS
# endpoint (the deprecated pelmorex streaming1/2:8080 hosts were announced to
# sunset ~Sept 2026, still open on 2026-10-27, and drop unregistered clients).
# When streaming is enabled the GeoRSS feed is retained only as the
# startup/reconnect backfill source; the coordinator's update_interval is
# repurposed as the periodic safety-resync cadence.
NAAD_STREAM_HOST = "streaming.alertready.ca"
NAAD_STREAM_PORT = 8443
# A NAADS heartbeat is a CAP <alert> whose <sender> starts with this prefix and
# whose <status> is "System"; it is emitted at least every 60 s and carries a
# <references> list of recent alert OIDs. Silence past the watchdog timeout forces
# a reconnect.
NAAD_STREAM_HEARTBEAT_SENDER_PREFIX = "NAADS-Heartbeat"
NAAD_STREAM_HEARTBEAT_TIMEOUT_S = 130
# Exponential reconnect backoff bounds (seconds).
NAAD_STREAM_BACKOFF_MIN_S = 1
NAAD_STREAM_BACKOFF_MAX_S = 60
# Periodic GeoRSS safety-resync interval (seconds) used as the coordinator
# update_interval when streaming, replacing the fast GeoRSS poll.
DEFAULT_STREAM_RESYNC_INTERVAL = 1800
# Floor between GeoRSS backfills triggered by a stream *reconnect*. Backoff only
# grows for connections that delivered nothing, so an endpoint that sends a
# heartbeat and then drops — or goes half-open — reconnects at the heartbeat or
# watchdog cadence with the backoff pinned at its floor, and every reconnect
# costs a full ~7 MB feed fetch. This bounds that to the GeoRSS poll cadence
# streaming replaced, so a flapping socket can never cost more than polling did.
# The periodic resync is never gated by it: that fetch is the availability signal.
NAAD_STREAM_BACKFILL_MIN_INTERVAL_S = DEFAULT_SCAN_INTERVAL
# The NAADS 48-hour short-term repository (issue #164): the LMD User Guide's
# sanctioned path for "automatic retrieval if an LMD missed an alert", and the
# only NAAD recovery source on the surviving domain. Every heartbeat lists the
# last ten alerts as (sender, identifier, sent) triples, and each is served at
# ``{base}/{YYYY-MM-DD}/{sent}I{identifier}.xml`` with ``:``, ``-`` and ``+``
# folded to ``_`` (see ``providers.eccc.repository_url``). Verified 2026-08-22:
# 372/372 CAP links on the GeoRSS index follow the rule, 10/10 heartbeat
# references fetched by constructed URL, and bodies were already present the
# instant they streamed. The repository cannot enumerate — directory paths 404 —
# so it serves reference-driven recovery only, not cold start.
NAAD_REPOSITORY_URL = "https://cap.alertready.ca"
# How many heartbeats may try to fetch one referenced alert before it is given
# up on. A reference stays in the heartbeat's last-ten window until ten newer
# alerts push it out, which on a quiet night is hours; unbounded, a body the
# repository will never serve (past 48 h, or a naming quirk) would cost a failed
# fetch and a warning every minute for all of that.
NAAD_REPOSITORY_FETCH_ATTEMPTS = 3

# Repairs issue ids (issue #163), suffixed with the entry id so each affected
# entry gets its own card. Also the translation keys under strings.json
# "issues". Raised from the configuration alone, whenever it matches — see
# issues.py for why there is no sunset detection.
ISSUE_ECCC_STREAMING_OFF = "eccc_streaming_off"
ISSUE_ECCC_FEED_SOURCE_PELMOREX = "eccc_feed_source_pelmorex"
ISSUE_LEARN_MORE_URL = "https://github.com/seevee/cap_alerts/issues/163"

# ECCC valid province codes
ECCC_PROVINCES = {
    "AB",
    "BC",
    "MB",
    "NB",
    "NL",
    "NS",
    "NT",
    "NU",
    "ON",
    "PE",
    "QC",
    "SK",
    "YT",
}

# MeteoAlarm's host sends no validators, so a poll asks HEAD for the feed's
# Content-Length and downloads only when it differs from the body it kept
# (#446). A change that keeps the length would go unseen, so the feed is
# downloaded whole this often whatever HEAD says. Measured 2026-11-11 over
# 24 h at a 10-minute cadence, all 38 countries: 160 of 5,361 consecutive
# pairs changed, every one of them in length. Seconds.
METEOALARM_FULL_REFRESH = 3 * 60 * 60
# The HEAD answers in 0.5 to 2.1 s (Norway, Germany, 2026-11-21). One that
# takes longer than this is abandoned and the poll downloads as before.
METEOALARM_HEAD_TIMEOUT = 30

# MeteoAlarm legacy Atom feed slugs, keyed by ISO 3166-1 alpha-2 country
# code. The feed URL is country-name-slugged, not code-slugged — verified
# against https://feeds.meteoalarm.org/feeds/meteoalarm-legacy-atom-<slug>.
METEOALARM_COUNTRY_SLUGS: dict[str, str] = {
    "AT": "austria",
    "BE": "belgium",
    "BA": "bosnia-herzegovina",
    "BG": "bulgaria",
    "HR": "croatia",
    "CY": "cyprus",
    "CZ": "czechia",
    "DK": "denmark",
    "EE": "estonia",
    "FI": "finland",
    "FR": "france",
    "DE": "germany",
    "GR": "greece",
    "HU": "hungary",
    "IS": "iceland",
    "IE": "ireland",
    "IL": "israel",
    "IT": "italy",
    "LV": "latvia",
    "LT": "lithuania",
    "LU": "luxembourg",
    "MT": "malta",
    "MD": "moldova",
    "ME": "montenegro",
    "NL": "netherlands",
    "MK": "republic-of-north-macedonia",
    "NO": "norway",
    "PL": "poland",
    "PT": "portugal",
    "RO": "romania",
    "RS": "serbia",
    "SK": "slovakia",
    "SI": "slovenia",
    "ES": "spain",
    "SE": "sweden",
    "CH": "switzerland",
    "UA": "ukraine",
    "UK": "united-kingdom",
}

METEOALARM_COUNTRIES = frozenset(METEOALARM_COUNTRY_SLUGS)

# Display labels for the country dropdown. Slugs like
# ``bosnia-herzegovina`` and ``republic-of-north-macedonia`` don't
# title-case correctly, so an explicit mapping is used.
METEOALARM_COUNTRY_NAMES: dict[str, str] = {
    "AT": "Austria",
    "BE": "Belgium",
    "BA": "Bosnia and Herzegovina",
    "BG": "Bulgaria",
    "HR": "Croatia",
    "CY": "Cyprus",
    "CZ": "Czechia",
    "DK": "Denmark",
    "EE": "Estonia",
    "FI": "Finland",
    "FR": "France",
    "DE": "Germany",
    "GR": "Greece",
    "HU": "Hungary",
    "IS": "Iceland",
    "IE": "Ireland",
    "IL": "Israel",
    "IT": "Italy",
    "LV": "Latvia",
    "LT": "Lithuania",
    "LU": "Luxembourg",
    "MT": "Malta",
    "MD": "Moldova",
    "ME": "Montenegro",
    "NL": "Netherlands",
    "MK": "Republic of North Macedonia",
    "NO": "Norway",
    "PL": "Poland",
    "PT": "Portugal",
    "RO": "Romania",
    "RS": "Serbia",
    "SK": "Slovakia",
    "SI": "Slovenia",
    "ES": "Spain",
    "SE": "Sweden",
    "CH": "Switzerland",
    "UA": "Ukraine",
    "UK": "United Kingdom",
}

# Country values a source entity may report that don't match the tables
# above. MeteoAlarm's own codes diverge from ISO 3166 ("UK" vs "GB"), and
# reverse geocoders report the ISO *official* English name — verified
# 2026-07-02 against BigDataCloud (GeoLocator's backend), which returns e.g.
# "United Kingdom of Great Britain and Northern Ireland (the)" and
# "North Macedonia". Name keys are casefolded and matched after stripping
# parenthetical suffixes.
METEOALARM_COUNTRY_CODE_ALIASES: dict[str, str] = {
    "GB": "UK",  # ISO 3166-1 alpha-2
    "EL": "GR",  # EU institutional code for Greece
}
METEOALARM_COUNTRY_NAME_ALIASES: dict[str, str] = {
    "united kingdom of great britain and northern ireland": "UK",
    "great britain": "UK",
    "north macedonia": "MK",
    "republic of moldova": "MD",
    "czech republic": "CZ",
}

# WMO SWIC source registry. Fetched at config-flow time to populate the
# source dropdown, and once per provider instance to resolve a source's
# authority feed (``capAlertFeed``, issue #210). The HTML index 403s, but the
# JSON endpoint serves with the integration's own User-Agent.
WMO_SOURCES_URL = "https://severeweather.wmo.int/v2/json/sources.json"

# WMO feed source (WMO options flow). The integration historically polled only
# the SWIC mirror (issue #210). SWIC retired the mirror's per-source RSS feeds
# on 2026-10-08 with no replacement (issue #333): 138 of 140 ids answer 404,
# and only ``cn-cma-xx`` and ``au-bom-en`` still serve. "auto" reads the feed
# the registry record names as the authority's own first, so its copy of an
# alert wins, and unions the mirror in by CAP identifier while it answers; a
# mirror on a 404 streak is probed on the slow cadence below instead of every
# poll. "mirror" / "authority" pin one feed. An absent option means "auto".
# For ~120 language feeds the authority feed is a folder on WMO's cap-sources
# bucket; the rest are national hosts, most of them RSS or Atom feeds of CAP
# links.
WMO_FEED_SOURCES: tuple[str, ...] = ("auto", "mirror", "authority")
DEFAULT_WMO_FEED_SOURCE = "auto"
WMO_CAP_SOURCES_BUCKET = "https://cap-sources.s3.amazonaws.com/"

# An authority index this large is re-read on the slower cadence below, and
# its last link list stands in between reads (issue #309). Sized for the one
# known case: ``cn-cma-xx``'s record names a ~950 KB, 1000-item bucket index
# that regenerates between polls, so every poll was a full download billed to
# WMO's bucket, about 8 GB a month per install; every other bucket index
# measured is under 60 KB. The store retains a tracked alert until its
# ``expires``, and the stand-in keeps the index's alerts in sight between
# reads anyway, so nothing ends on absence for being read less often.
WMO_HEAVY_INDEX_BYTES = 256 * 1024
WMO_HEAVY_INDEX_INTERVAL = timedelta(minutes=30)
# How long a read that keeps failing may go on standing in. Past this the
# failure propagates like any feed failure, and the index's alerts go absent
# the way they did before the cadence existed; without a bound, an index that
# went away for good would keep its last link list in sight forever.
WMO_HEAVY_INDEX_STAND_IN_LIMIT = 3 * WMO_HEAVY_INDEX_INTERVAL

# Consecutive mirror 404s under "auto" before the mirror is only probed once
# per ``WMO_HEAVY_INDEX_INTERVAL`` (issue #333). More than one, because for
# ``cn-cma-xx`` the mirror is the fresher feed (the authority index is heavy
# and re-read every 30 min), and a single CloudFront 404 should not cost that
# freshness; three wasted requests per restart elsewhere is noise.
WMO_MIRROR_GONE_STREAK = 3

# WMO Severe Weather Information Centre (SWIC) source IDs, keyed
# {country}-{agency}-{lang}. The per-source feed is the authority's own, from
# its registry record; the SWIC mirror that used to serve each id at
# https://severeweather.wmo.int/v2/cap-alerts/{source-id}/rss.xml was retired
# in October 2026 (CONF_FEED_SOURCE above).
# Offline fallback for the config-flow dropdown when the live registry
# (WMO_SOURCES_URL) is unreachable; the flow accepts a custom value, so any
# valid SWIC source ID still works. Every entry below was verified reachable
# on the live SWIC mirror on 2026-05-24 (cross-checked against the registry);
# sg-mss-en, tl-dnmg-en, and the SE-Asia alternate-language feeds
# (id-inatews-en, th-tmd-en, tl-dnmg-pt, tl-dnmg-tet) were added and
# verified 2026-05-28.
WMO_SOURCE_NAMES: dict[str, str] = {
    # Americas
    "mx-smn-es": "Mexico (SMN, Spanish)",
    "br-inmet-pt": "Brazil (INMET, Portuguese)",
    "ar-smn-es": "Argentina (SMN, Spanish)",
    "cl-meteo-es": "Chile (DMC, Spanish)",
    # Asia / Pacific
    "in-imd-en": "India (IMD, English)",
    "cn-cma-xx": "China (CMA)",
    "id-inatews-id": "Indonesia (InaTEWS, Indonesian)",
    "id-inatews-en": "Indonesia (InaTEWS, English)",
    "ph-pagasa-en": "Philippines (PAGASA, English)",
    "sg-mss-en": "Singapore (MSS, English)",
    "th-tmd-th": "Thailand (TMD, Thai)",
    "th-tmd-en": "Thailand (TMD, English)",
    "tl-dnmg-en": "Timor-Leste (DNMG, English)",
    "tl-dnmg-pt": "Timor-Leste (DNMG, Portuguese)",
    "tl-dnmg-tet": "Timor-Leste (DNMG, Tetum)",
    "au-bom-en": "Australia (BoM, English)",
    "nz-nms-en": "New Zealand (MetService, English)",
    # Middle East / Africa
    "sa-ncm-ar": "Saudi Arabia (NCM, Arabic)",
    "eg-ema-en": "Egypt (EMA, English)",
    "za-saws-en": "South Africa (SAWS, English)",
    "ke-kmd-en": "Kenya (KMD, English)",
    "ng-nimet-en": "Nigeria (NIMET, English)",
    "gh-gmet-en": "Ghana (GMet, English)",
    "sn-anacim-fr": "Senegal (ANACIM, French)",
    "tz-tma-en": "Tanzania (TMA, English)",
}

# Primary subtags observed in live SWIC CAP bodies (all 140 registry sources
# swept 2026-08-03). Seeds the options-flow language dropdown, which accepts a
# custom value — this is a convenience list, not an exhaustive or validated
# set, and a tag absent from it (or carrying script/region subtags, e.g.
# "zh-Hans", "pt-BR") is still accepted and matched by the provider.
WMO_LANGUAGES: tuple[str, ...] = (
    "auto",
    "ar",
    "bg",
    "bs",
    "cnr",
    "cs",
    "da",
    "de",
    "el",
    "en",
    "es",
    "et",
    "fi",
    "fr",
    "he",
    "hr",
    "hu",
    "id",
    "is",
    "it",
    "kl",
    "lt",
    "lv",
    "mk",
    "mt",
    "nl",
    "no",
    "pl",
    "pt",
    "rm",
    "ro",
    "ru",
    "sk",
    "sl",
    "sr",
    "sv",
    "th",
    "zh",
)

# GDACS (Global Disaster Alert and Coordination System). Two RSS indexes, and
# neither is a superset of the other — both are polled and unioned (probed
# 2026-08-08):
#
# * ``rss.xml`` lists *current* events, whatever their age: a cyclone stays for
#   as long as it runs (12.9d observed), a flood 81.9d, a drought 403.9d. It is
#   the lifecycle feed. But it also gates on significance — every earthquake in
#   it was M≥5.5 and every one it excluded M≤5.1 — and it retires even those
#   after about four days (M5.6 at 90.4h present, M5.7 at 98.4h gone).
# * ``rss_24h.xml`` lists everything created or modified in the last day
#   regardless of significance, which is the only place the M4.5–5.4
#   earthquakes appear. Ten of its eighteen items were absent from ``rss.xml``
#   on the sampled poll. It windows on *modification* time, so a long-running
#   event that keeps updating stays in it too.
#
# There is no per-event CAP document to fetch. ``cap.aspx`` reads only its
# ``eventtype`` parameter and returns the newest event of that type whatever
# ``eventid`` is passed, so every event of a type resolved to one body; the
# per-event path each RSS item advertises in ``<gdacs:cap>`` exists only for
# cyclones and answers HTTP 200 with an HTML page for everything else. The RSS
# item itself is the record — see ``providers/gdacs.py``.
GDACS_RSS_CURRENT_URL = "https://www.gdacs.org/xml/rss.xml"
GDACS_RSS_24H_URL = "https://www.gdacs.org/xml/rss_24h.xml"

# How long an index that fails may be stood in for by its last good read (#523). No
# GDACS alert carries an ``expires``, so without a stand-in one failed index
# ends every alert only it lists and the next good read creates them again:
# on 2026-12-14 a connection reset on ``rss.xml``, with ``rss_24h.xml``
# answering, ended four droughts twice and re-issued them five minutes later.
# What the stand-in costs is that an event GDACS withdraws during the outage
# stays in sight until the index answers or the bound runs out. The bound is
# BBK's (``BBK_INDEX_STAND_IN_LIMIT``), not a measurement: the longest run of
# failed GDACS polls on record is 15 minutes. Past it the index's alerts go
# absent as they did before, so an index that went away for good does not
# keep its last items in sight forever.
GDACS_INDEX_STAND_IN_LIMIT = timedelta(minutes=90)

# Per-event geometry, keyed by the episode the RSS item names. The episode id
# in the path makes each URL immutable, so the shared content cache can hold
# it until the event actually revises. 2.5–10.6 KiB for every hazard type
# except cyclones, whose forecast track and wind radii push them to ~340 KiB.
GDACS_GEOJSON_URL = (
    "https://www.gdacs.org/contentdata/resources/{eventtype}/{eventid}"
    "/geojson_{eventid}_{episodeid}.geojson"
)

# GDACS hazard codes → display labels, for the options-flow event-type filter.
# The codes are the values of the RSS item's ``gdacs:eventtype`` element.
GDACS_EVENT_TYPES: dict[str, str] = {
    "EQ": "Earthquake",
    "TC": "Tropical Cyclone",
    "FL": "Flood",
    "VO": "Volcano",
    "DR": "Drought",
    "WF": "Wildfire",
    "TS": "Tsunami",
}

# CAP classification per hazard code, as ``(category, certainty)``. Harvested
# from the envelopes GDACS's own CAP bodies carry per type (probed 2026-08-08)
# rather than assigned here, so the values match what the feed says about
# itself: floods and droughts are ``Geo``, not ``Met``, and only cyclones are
# ``Met``. Wildfires are the one gap — GDACS publishes no <category> for them,
# so ``Fire`` is ours, taken from the CAP 1.2 enumeration.
GDACS_CAP_CLASSIFICATION: dict[str, tuple[str, str]] = {
    "EQ": ("Geo", "Observed"),
    "TS": ("Geo", "Observed"),
    "VO": ("Geo", "Unknown"),
    "FL": ("Geo", "Unknown"),
    "DR": ("Geo", "Unknown"),
    "TC": ("Met", "Unknown"),
    "WF": ("Fire", "Unknown"),
}

# GDACS alert levels in ascending severity. This is GDACS's own impact scale,
# used both as a pre-fetch volume threshold and — since no per-event CAP body
# exists to read a <severity> from — as the source of the alert's CAP severity
# (see ``providers.gdacs``). Green events, wildfires and earthquakes above all,
# are high-volume, so a user can raise the floor to Orange or Red and never pay
# for the geometry below it.
GDACS_ALERT_LEVELS: tuple[str, ...] = ("Green", "Orange", "Red")

# The default floor is Orange, the one place a GDACS default is not "everything
# the feed offers". A green floor is 327 events worldwide — 280 of them green
# wildfires — and a global entry would mint an entity for each; Orange leaves 7
# (both measured live, 2026-08-08). Cold-fetching all 327 also takes ~17 s of
# the coordinator's 30 s timeout, so the widest setting is the one with the
# least headroom for a slow network. A user who wants the green tail can still
# ask for it — they just take on both costs knowingly.
GDACS_DEFAULT_ALERT_LEVEL = "Orange"

# BBK (Bundesamt für Bevölkerungsschutz und Katastrophenhilfe) — the backend
# behind the German NINA warning app (issue #66). Public, unauthenticated, CAP
# 1.2 serialized as JSON. Two index shapes, one detail shape:
#
# * ``dashboard/{ars}.json`` lists the warnings relevant to one district. The
#   ARS (Amtlicher Regionalschlüssel) is twelve digits and the endpoint answers
#   only at *Kreis* level — the first five digits, zero-padded (probed
#   2026-09-19: ``010510000000`` → 200, its municipality ``010510011011`` →
#   404, an unknown twelve-digit code → 404, a malformed one → 400). That 404
#   is what the config flow's scope check reads.
# * ``{channel}/mapData.json`` is the national index of one channel. GPS and
#   tracker scopes union all five, then keep the alerts whose polygon contains
#   the point. There is no channel option: the civil-protection channels are
#   the reason the provider exists, and the DWD channel is the same warnings
#   MeteoAlarm Germany relays, so a user who has both simply gets both.
# * ``warnings/{id}.json`` is the CAP document; ``warnings/{id}.geojson`` its
#   polygons. Both are keyed by the immutable per-revision id, so the shared
#   content cache holds them until the revision changes.
BBK_API_BASE = "https://warnung.bund.de/api31"
BBK_DASHBOARD_URL = BBK_API_BASE + "/dashboard/{ars}.json"
BBK_MAPDATA_URL = BBK_API_BASE + "/{channel}/mapData.json"
BBK_WARNING_URL = BBK_API_BASE + "/warnings/{warning_id}.json"
BBK_GEOJSON_URL = BBK_API_BASE + "/warnings/{warning_id}.geojson"

# The channels warnung.bund.de indexes, as they appear in the mapData path.
# The DWD channel is the severity-filtered relay (NINA shows Warnstufen 3–5:
# ``Moderate`` was live on 2026-09-19, ``Minor`` never is); LHP is the
# federal-state flood portal. Ordered as the app lists them.
BBK_CHANNELS: tuple[str, ...] = ("mowas", "katwarn", "biwapp", "lhp", "dwd")

# How long a channel index that fails may be stood in for by its last good
# read (#453). The civil-protection channels publish no ``expires``, so without
# a stand-in one failed index ends every warning on that channel and the next
# good read creates them again. The stand-in cannot hold a withdrawn warning
# in sight: its document is revalidated every poll and a withdrawal answers
# with the redirect into ``archive/`` whatever the index says. What it does
# cost is that a warning first listed during the outage waits for the index.
# The bound is WMO's (``WMO_HEAVY_INDEX_STAND_IN_LIMIT``), not a measurement:
# no outage of a single channel has been captured. Past it the channel's
# warnings go absent as they did before, so an index that went away for good
# does not keep its last rows in sight forever.
BBK_INDEX_STAND_IN_LIMIT = timedelta(minutes=90)

# Warning-id prefix → channel, for the ``bbk_channel`` parameter. The prefix
# names the originating source on every id the API mints; ``dwdmap.`` is the
# DWD channel's map-layer document (what mapData lists) and ``dwd.`` the
# district document (what a dashboard lists) — both DWD.
BBK_ID_PREFIX_CHANNELS: dict[str, str] = {
    "mow": "mowas",
    "kat": "katwarn",
    "biw": "biwapp",
    "lhp": "lhp",
    "dwd": "dwd",
    "dwdmap": "dwd",
}

# Width of a full Regionalschlüssel, and the leading digits that name a Kreis.
BBK_ARS_LENGTH = 12
BBK_ARS_KREIS_DIGITS = 5

# ``<language>`` tags observed in BBK ``info[]`` blocks (both channels sampled
# 2026-08-03 and 2026-09-19). DWD writes ``de-DE``, MoWaS ``de`` plus
# ``de-LS`` — *Leichte Sprache*, the German easy-read register — and the
# translations differ in case between channels (``en`` / ``EN``), so matching
# is casefolded and falls back to the primary subtag. ``de-LS`` is offered as
# its own choice: an exact match wins where a document carries it, and plain
# German is what the primary-subtag fallback yields where it does not. The
# options form shows these exactly; there is no custom value because the set
# is the feed's, not a registry's.
BBK_LANGUAGES: tuple[str, ...] = (
    "auto",
    "de",
    "de-LS",
    "en",
    "ar",
    "es",
    "fr",
    "pl",
    "ru",
    "tr",
)

# Australian state emergency services (issue #127). Each state runs its own
# agency and publishes its own feed, but four of them publish the same profile:
# an EDXL-DE ``EDXLDistribution`` envelope carrying one CAP-AU 1.0 ``<alert>``
# per ``contentObject`` (all four profiled 2026-09-19). One provider, one entry
# per state; the state picks the URL. Victoria (GeoJSON, not CAP), SA, NT and
# ACT publish no CAP and are out of scope.
#
# Keyed by ISO 3166-2 subdivision suffix, which is also what every feed writes
# in its own ``<geocode>``. Values are ``(agency, url)``.
AU_FEEDS: dict[str, tuple[str, str]] = {
    "NSW": (
        "NSW Rural Fire Service",
        "https://www.rfs.nsw.gov.au/feeds/majorIncidentsCAP.xml",
    ),
    "QLD": (
        "Queensland Fire Department",
        (
            "https://publiccontent-gis-psba-qld-gov-au.s3.amazonaws.com"
            "/content/Feeds/BushfireCurrentIncidents/bushfireAlert_capau.xml"
        ),
    ),
    "WA": (
        "DFES Emergency WA",
        "https://api.emergency.wa.gov.au/v1/capau",
    ),
    "TAS": (
        "TasALERT",
        "https://alert.tas.gov.au/data/cap-au.xml",
    ),
}

# Labels for the state picker, in the order the form offers them.
AU_STATE_LABELS: dict[str, str] = {
    "NSW": "New South Wales (NSW RFS)",
    "QLD": "Queensland (QFD)",
    "WA": "Western Australia (DFES)",
    "TAS": "Tasmania (TasALERT)",
}

# The Australian Warning System's three tiers, ascending. This is the national
# ladder every state agency publishes under, and it is where the real severity
# lives: CAP ``<severity>`` is uniform or near-uniform on every feed, while
# ``AlertLevel`` (a CAP parameter on NSW, QLD and TAS; the headline prefix on
# WA) says Advice / Watch and Act / Emergency Warning. Below the ladder sit the
# agencies' own informational tiers (QLD ``Information``, NSW ``Not
# Applicable`` and ``Planned Burn``), which the floor option's ``All`` keeps.
AU_ALERT_LEVELS: tuple[str, ...] = ("Advice", "Watch and Act", "Emergency Warning")

# Sentinel for "no floor" in the options form. Unlike GDACS the widest setting
# is the default: a state feed is not a global one, and a planned burn is
# something a user in that state may well want on the map.
AU_ALERT_LEVEL_ALL = "All"

# GeoSphere Austria, the former ZAMG (issue #300). The Warn API answers a point
# with its municipality (number, name, MultiPolygon) and every warning on it,
# full text included, so one request per entry per poll is the whole fetch. It
# is GeoJSON, not CAP, and in EPSG:31287 metres; ``providers/austria_lambert``
# reprojects. The national ``getWarnstatus`` index exists but buys a point
# entry nothing: it carries no text, and its HEAD ``Last-Modified`` is the time
# of the request rather than of the data (probed 2026-10-27), so it is no
# change token either. Outside Austria the endpoint answers 404, which is what
# the config flow's scope check reads.
GEOSPHERE_API_BASE = "https://warnungen.zamg.at/wsapp/api"
GEOSPHERE_WARNINGS_URL = GEOSPHERE_API_BASE + "/getWarningsForCoords"
# The public warning map framed on a bbox in native metres. The site's own
# per-municipality page needs a state slug the API does not return, and
# redirects to exactly this form anyway.
GEOSPHERE_MAP_URL = "https://warnungen.zamg.at/wsapp/{lang}/alle/heute/{bbox}"

# The ``lang`` values the API takes, the default first. German is the source
# text; English is GeoSphere's translation of it.
GEOSPHERE_LANGUAGES: tuple[str, ...] = ("de", "en")

# ``warntypid`` → the event name per language. The German names follow the
# API's own headlines ("Gelbe Windwarnung von ..."); type 1 is "storm" in the
# spec's enum and "Wind" in every headline, and the headline wins.
GEOSPHERE_WARN_TYPES: dict[int, dict[str, str]] = {
    1: {"de": "Windwarnung", "en": "Wind warning"},
    2: {"de": "Regenwarnung", "en": "Rain warning"},
    3: {"de": "Schneewarnung", "en": "Snow warning"},
    4: {"de": "Glatteiswarnung", "en": "Black ice warning"},
    5: {"de": "Gewitterwarnung", "en": "Thunderstorm warning"},
    6: {"de": "Hitzewarnung", "en": "Heat warning"},
    7: {"de": "Kältewarnung", "en": "Cold warning"},
}

# ``warnstufeid`` (1 yellow, 2 orange, 3 red) → CAP severity, the same colour
# ladder MeteoAlarm relays GeoSphere's warnings on.
GEOSPHERE_LEVEL_SEVERITY: dict[int, str] = {1: "Moderate", 2: "Severe", 3: "Extreme"}

# U.S. Tsunami Warning Centers (issue #298): NTWC Palmer (``PAAQ``) and PTWC
# Honolulu (``PHEB``). tsunami.gov publishes no feed. Each product has one JSON
# slot, ``events/json/{TWCID}{WMOID}.json``, holding its latest bulletin, and
# that slot's ``eventDir`` plus ``{TWCID}CAP.xml`` is the bulletin's CAP. A
# slot keeps its last bulletin forever (PAAQWEAK51 still held a 2025-09-18
# cancellation on 2026-10-27) and 404s until the product is first issued.
TWC_BASE_URL = "https://www.tsunami.gov"
TWC_SLOT_URL = TWC_BASE_URL + "/events/json/{slot}.json"

# Domestic regions → (label, slots). Each region has a warning product
# (Warning / Advisory / Watch, ending in a Tsunami Cancellation) and an
# information-statement product, and an entry polls both. Keyed by a short
# region code stored under ``CONF_PROVINCE``, as the AU state is.
#
# PAAQWEXX30 has never been issued (its slot 404s) and is assumed by symmetry
# with XX32; a 404 slot reads as empty, so the guess costs nothing until NTWC
# issues an East or Gulf coast warning and proves it. The international threat
# products (PHEBWEPA40/42, PHEBWECA41/43) are out: they publish no ``expires``
# and need a termination lookup the provider does not have yet.
TWC_REGIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "AK": ("Alaska, British Columbia, U.S. West Coast", ("PAAQWEAK51", "PAAQWEAK53")),
    "EC": ("U.S. East and Gulf coasts", ("PAAQWEXX30", "PAAQWEXX32")),
    "HI": ("Hawaii", ("PHEBWEHW40", "PHEBWEHW42")),
    "GU": ("Guam and the Northern Mariana Islands", ("PHEBWEGM40", "PHEBWEGM42")),
    "AS": ("American Samoa", ("PHEBWEZS40", "PHEBWEZS42")),
    "PR": ("Puerto Rico and the U.S. Virgin Islands", ("PHEBWECA40", "PHEBWECA42")),
}

# Restart restore of the lifecycle fields (issue #350): one
# ``.storage/cap_alerts.<entry_id>`` file per config entry holding, per live
# alert, the handful of fields the boot removal payload and the absence rule
# read. Bump the version only with a migration: a file the Store cannot read
# is a restore lost, not an error.
RESTORE_STORAGE_VERSION = 1
# Coalescing delay before a changed set is written, so a burst of updates in
# one outbreak costs one write rather than one per reconciliation.
RESTORE_SAVE_DELAY = 10  # seconds
