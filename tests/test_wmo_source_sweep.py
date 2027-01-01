"""The WMO source sweep, run against made-up feeds (#530, #539).

``scripts/wmo_source_sweep.py`` polls each registry source with the
integration's own provider and sorts the result into six rows. It is run by
hand before a prerelease, so nothing in the suite would notice if it stopped
telling the rows apart, or if a change to the provider or the cache made it
read every document of every source.

No network is used. Each source here has only a mirror feed, since the
registry stand-in names no authority.
"""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from pathlib import Path
from typing import Any, Self

import pytest

from custom_components.cap_alerts.const import WMO_SOURCES_URL
from custom_components.cap_alerts.providers.wmo import WMO_RSS_URL
from tests.conftest import StubSession

_ROOT = Path(__file__).parent.parent
_REGISTRY: dict[str, Any] = {"sources": []}
_CAP = (_ROOT / "tests" / "fixtures" / "wmo_cap_1.xml").read_text()


@pytest.fixture(scope="module")
def sweep_mod() -> Any:
    spec = importlib.util.spec_from_file_location(
        "wmo_source_sweep", _ROOT / "scripts" / "wmo_source_sweep.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["wmo_source_sweep"] = module
    spec.loader.exec_module(module)
    return module


def _feed(source_id: str) -> str:
    return WMO_RSS_URL.format(source_id=source_id)


def _rss(links: list[str]) -> str:
    items = "".join(f"<item><link>{link}</link></item>" for link in links)
    return f'<?xml version="1.0"?><rss version="2.0"><channel>{items}</channel></rss>'


def _docs(host: str, count: int, scheme: str = "https") -> list[str]:
    return [f"{scheme}://{host}/{n}.xml" for n in range(count)]


def _responses() -> dict[str, Any]:
    """One source per row, and South Africa's shape beside the plain failure."""
    good, gone, down, plain = (
        _docs("good.example", 8),
        _docs("gone.example", 2),
        _docs("down.example", 2),
        _docs("plain.example", 4, "http"),
    )
    return {
        _feed("aa-ok"): _rss(good),
        **dict.fromkeys(good, _CAP),
        _feed("bb-empty"): _rss([]),
        _feed("cc-gone"): _rss(gone),
        _feed("dd-down"): _rss(down),
        **dict.fromkeys(down, (503, "")),
        _feed("ee-plain"): _rss(plain),
        **dict.fromkeys(plain, (521, "")),
        "https://plain.example/0.xml": _CAP,
        # ff-nofeed: its feed is absent, which the stub answers with 404.
    }


_SOURCES = ["aa-ok", "bb-empty", "cc-gone", "dd-down", "ee-plain", "ff-nofeed"]


async def _sweep(sweep_mod: Any, session: Any, sources: list[str], **kw: Any) -> dict:
    rows = await sweep_mod.sweep(session, sources, _REGISTRY, **kw)
    assert [row.source_id for row in rows] == sources
    return {row.source_id: row for row in rows}


@pytest.mark.asyncio
async def test_each_source_lands_in_its_row(sweep_mod):
    rows = await _sweep(sweep_mod, StubSession(_responses()), _SOURCES)
    assert {source_id: row.verdict for source_id, row in rows.items()} == {
        "aa-ok": "ok",
        "bb-empty": "empty",
        "cc-gone": "gone",
        "dd-down": "unreadable",
        "ee-plain": "unreadable",
        "ff-nofeed": "index-failed",
    }
    assert (rows["cc-gone"].listed, rows["cc-gone"].gone, rows["cc-gone"].failed) == (
        2,
        2,
        0,
    )
    assert (rows["dd-down"].listed, rows["dd-down"].failed) == (2, 2)
    assert "HTTP 503" in rows["dd-down"].reason
    assert "HTTP 404" in rows["ff-nofeed"].reason


@pytest.mark.asyncio
async def test_one_body_read_spares_the_rest_of_the_list(sweep_mod):
    """The provider asks five at a time, so that many may be in flight when
    the first body arrives. The other documents are never asked for."""
    session = StubSession(_responses())
    rows = await _sweep(sweep_mod, session, ["aa-ok"])
    asked = [url for url in session.requested if "good.example" in url]
    assert rows["aa-ok"].listed == 8
    assert 1 <= len(asked) <= 5


@pytest.mark.asyncio
async def test_unreadable_http_links_are_asked_again_over_https(sweep_mod):
    """South Africa's shape (#539): the links are http and fail, and the same
    paths over https answer. Three are asked, however many are listed."""
    session = StubSession(_responses())
    rows = await _sweep(sweep_mod, session, ["dd-down", "ee-plain"])
    assert rows["ee-plain"].http_links == 4
    assert rows["ee-plain"].https_retry == [
        ("521", "200"),
        ("521", "404"),
        ("521", "404"),
    ]
    assert rows["dd-down"].http_links == 0
    assert rows["dd-down"].https_retry == []


@pytest.mark.asyncio
async def test_the_registry_is_not_read_again_per_source(sweep_mod):
    session = StubSession(_responses())
    await _sweep(sweep_mod, session, _SOURCES)
    assert WMO_SOURCES_URL not in session.requested


class _HangingSession(StubSession):
    """Never answers the feed it is told to hold."""

    def __init__(self, responses: dict[str, Any], held: str) -> None:
        super().__init__(responses)
        self._held = held

    def get(self, url: str, **kwargs: Any) -> Any:
        if url != self._held:
            return super().get(url, **kwargs)

        class _Never:
            async def __aenter__(self) -> Self:
                await asyncio.sleep(3600)
                return self

            async def __aexit__(self, *args: object) -> None:
                pass

        return _Never()


@pytest.mark.asyncio
async def test_a_feed_that_never_answers_is_a_timeout_not_a_hang(sweep_mod):
    session = _HangingSession(_responses(), _feed("gg-slow"))
    rows = await _sweep(sweep_mod, session, ["gg-slow", "aa-ok"], timeout=0.05)
    assert rows["gg-slow"].verdict == "index-timeout"
    assert rows["aa-ok"].verdict == "ok"


@pytest.mark.asyncio
async def test_the_report_counts_every_row_and_lists_the_ones_to_read(sweep_mod):
    rows = await sweep_mod.sweep(StubSession(_responses()), _SOURCES, _REGISTRY)
    text = sweep_mod.report(rows)
    first, *rest = text.splitlines()
    assert first == ("sources 6: empty 1, gone 1, index-failed 1, ok 1, unreadable 2")
    assert [line.split()[1] for line in rest] == [
        "dd-down",
        "ee-plain",
        "cc-gone",
        "ff-nofeed",
    ]
    plain = next(line for line in rest if "ee-plain" in line)
    assert "http links 4" in plain
    assert "over https: 521 -> 200, 521 -> 404, 521 -> 404" in plain
