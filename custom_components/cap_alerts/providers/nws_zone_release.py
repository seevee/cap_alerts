"""Where the NWS zone dataset is published, and installing the one this release wants (#316).

``providers/nws_zone_fetch.py`` knows how to fetch a dataset safely and does
not know where one lives. This module is the other half: it names the dataset
this release wants and the address it is published at, and hands both to the
download, so that whatever offers it, a step of the form or a repair, uses
the same address and asks for the same file.

Each dataset is attached to the GitHub release that first lists its SHA-256 in
``KNOWN_ZONE_DATA`` (``scripts/publish.sh --zone-data``), as an asset named
``cap_alerts.nws_zones.jsonl.gz``. A release that adds a dataset therefore
adds its tag here in the same change. Until that release is published the
address answers 404 and the download fails with ``download_failed``, which
leaves the file a person can place by hand as the way in.

GitHub answers a release asset address with a redirect to the host that
serves the file. Measured on 1 December 2026, that host was
``release-assets.githubusercontent.com``. The download follows a redirect only
to a host named here, so if GitHub moves its assets the download is refused
with ``blocked`` until this list is updated, and nothing is fetched from a
host nobody chose.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .nws_zone_data import KNOWN_ZONE_DATA
from .nws_zone_fetch import Progress, async_download_zone_data

# The name ``scripts/publish.sh`` gives the asset (``ZONE_ASSET_NAME`` there).
ZONE_DATA_ASSET: Final = "cap_alerts.nws_zones.jsonl.gz"
RELEASES_URL: Final = "https://github.com/seevee/cap_alerts/releases/download"
ASSET_HOSTS: Final = frozenset({"github.com", "release-assets.githubusercontent.com"})

# SHA-256 of each published dataset -> the tag of the release it is attached
# to. Every hash in ``KNOWN_ZONE_DATA`` has one; a test holds the two lists
# together. Append only, like ``KNOWN_ZONE_DATA``.
ZONE_DATA_RELEASES: Final[dict[str, str]] = {
    "c985ed4fbfe4a320a4f3301576b5d6d7fa6f98e1e82e59384a1861b91ae5ee58": "v0.9.0-alpha.3",
}


def newest_dataset(known: Mapping[str, str]) -> str:
    """The hash of the dataset built from the newest NWS shapefiles.

    ``known`` maps each hash to the date of the shapefiles, ``YYYY-MM-DD``,
    as ``KNOWN_ZONE_DATA`` does. Of two built from the same shapefiles the one
    listed last is meant: the list is append only, so it is the later build.
    """
    return max(reversed(list(known)), key=lambda sha: known[sha])


# The dataset this release installs. A file that is any other published
# dataset still loads.
WANTED_ZONE_DATA: Final = newest_dataset(KNOWN_ZONE_DATA)


def published_url(sha256: str = WANTED_ZONE_DATA) -> str:
    """The address a published dataset can be fetched from.

    Raises ``KeyError`` for a hash no release carries.
    """
    return f"{RELEASES_URL}/{ZONE_DATA_RELEASES[sha256]}/{ZONE_DATA_ASSET}"


async def async_install_published_zone_data(
    hass: HomeAssistant, *, progress: Progress | None = None
) -> str:
    """Download the dataset this release wants and install it. Returns its SHA-256.

    Raises ``ZoneDataFetchError`` with a ``reason`` a screen can show; the file
    at the fixed path is then as it was. ``progress`` is called with the bytes
    received so far and the size announced, if any.

    The request carries Home Assistant's ordinary user agent and not this
    integration's own, which has a token in it that is the installation's.
    The weather services ask for that; GitHub does not need it.
    """
    return await async_download_zone_data(
        hass,
        async_get_clientsession(hass),
        published_url(),
        WANTED_ZONE_DATA,
        allowed_hosts=ASSET_HOSTS,
        progress=progress,
    )
