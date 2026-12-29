"""Where the NWS zone dataset is published, and asking for the right one (#316)."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from custom_components.cap_alerts.providers import nws_zone_release
from custom_components.cap_alerts.providers.nws_zone_data import (
    KNOWN_ZONE_DATA,
    ZONE_DATA_FILENAME,
)
from custom_components.cap_alerts.providers.nws_zone_release import (
    ASSET_HOSTS,
    WANTED_ZONE_DATA,
    ZONE_DATA_ASSET,
    ZONE_DATA_RELEASES,
    published_url,
)

_ROOT = Path(__file__).resolve().parent.parent


def test_every_dataset_this_release_accepts_has_a_release_to_come_from():
    """A dataset added without a tag could be read but never downloaded."""
    assert set(ZONE_DATA_RELEASES) == set(KNOWN_ZONE_DATA)
    for tag in ZONE_DATA_RELEASES.values():
        assert re.fullmatch(r"v\d+\.\d+\.\d+(-(alpha|beta|rc)\.\d+)?", tag)


def test_the_dataset_installed_is_the_newest():
    assert WANTED_ZONE_DATA in KNOWN_ZONE_DATA
    assert KNOWN_ZONE_DATA[WANTED_ZONE_DATA] == max(KNOWN_ZONE_DATA.values())
    # Whatever order the hashes were added in.
    known = {"a" * 64: "2026-04-16", "b" * 64: "2027-03-02", "c" * 64: "2026-11-30"}
    assert nws_zone_release.newest_dataset(known) == "b" * 64


def test_of_two_built_from_the_same_shapefiles_the_later_build_is_installed():
    """A builder fix gives a new file for the same NWS release."""
    known = {"a" * 64: "2026-04-16", "b" * 64: "2026-04-16"}
    assert nws_zone_release.newest_dataset(known) == "b" * 64


def test_the_address_is_the_asset_the_publish_script_attaches():
    """Measured on 1 December 2026: this address redirected to the file,
    3,660,899 bytes with the pinned SHA-256."""
    assert published_url() == (
        "https://github.com/seevee/cap_alerts/releases/download/"
        "v0.9.0-alpha.3/cap_alerts.nws_zones.jsonl.gz"
    )
    publish = (_ROOT / "scripts" / "publish.sh").read_text(encoding="utf-8")
    assert f"ZONE_ASSET_NAME={ZONE_DATA_ASSET}\n" in publish
    # A file fetched by hand needs no renaming before it is put in place.
    assert ZONE_DATA_ASSET == ZONE_DATA_FILENAME
    with pytest.raises(KeyError):
        published_url("0" * 64)


def test_a_redirect_may_lead_only_to_github_and_its_asset_host():
    assert ASSET_HOSTS == {"github.com", "release-assets.githubusercontent.com"}


async def test_the_download_is_asked_for_by_hash_from_the_release(hass, monkeypatch):
    asked: dict[str, Any] = {}

    async def download(hass_, session, url, sha256, **kwargs):
        asked.update(url=url, sha256=sha256, **kwargs)
        return sha256

    monkeypatch.setattr(nws_zone_release, "async_download_zone_data", download)
    seen: list[tuple[int, int | None]] = []

    got = await nws_zone_release.async_install_published_zone_data(
        hass, progress=lambda received, size: seen.append((received, size))
    )

    assert got == WANTED_ZONE_DATA
    assert asked["url"] == published_url() and asked["sha256"] == WANTED_ZONE_DATA
    assert asked["allowed_hosts"] == ASSET_HOSTS
    # Nothing that identifies the installation goes to GitHub.
    assert "user_agent" not in asked
    asked["progress"](10, 100)
    assert seen == [(10, 100)]
