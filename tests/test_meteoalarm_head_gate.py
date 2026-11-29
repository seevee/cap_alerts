"""The HEAD gate on MeteoAlarm's country feeds (#446).

``feeds.meteoalarm.org`` sends no ``ETag`` or ``Last-Modified`` and ignores
``Accept-Encoding``, so a poll used to download the whole country feed every
time: about 10 MB for Germany, changed or not. The host does answer ``HEAD``
with an honest ``Content-Length``, and the body is byte-stable between
changes, so the provider keeps the last body per country, asks ``HEAD``, and
downloads only when the length differs.

What these tests hold it to:

* an unchanged length costs a ``HEAD`` and no download, and gives the alerts
  the kept body gives;
* anything else about the ``HEAD`` (another length, no length, an error
  status, a failure, a timeout) downloads, as before the gate existed;
* the feed is downloaded whole once a refresh period has passed, whatever
  ``HEAD`` says, since a change that kept its length would otherwise never
  be seen;
* entries on one country share one read, and a body that did not read as a
  feed is not kept to be replayed.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import pytest

from custom_components.cap_alerts.const import (
    CONF_COUNTRY,
    METEOALARM_FULL_REFRESH,
    METEOALARM_HEAD_TIMEOUT,
)
from custom_components.cap_alerts.providers import ProviderError, meteoalarm

_FIXTURE_DIR = Path(__file__).parent / "fixtures"
_NO = meteoalarm.METEOALARM_FEED_URL.format(country="norway")
_SE = meteoalarm.METEOALARM_FEED_URL.format(country="sweden")
_QUIET = b'{"warnings": []}'


def _norway() -> bytes:
    return (_FIXTURE_DIR / "meteoalarm_no.json").read_bytes()


class _Response:
    def __init__(self, status: int, body: bytes, headers: dict[str, str]):
        self.status = status
        self._body = body
        self.headers = headers

    async def read(self) -> bytes:
        return self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Failing:
    """A request that raises when it is entered, as a failed connection does."""

    def __init__(self, error: BaseException):
        self._error = error

    async def __aenter__(self):
        raise self._error

    async def __aexit__(self, *exc):
        return False


class _Held(_Response):
    """A response that does not arrive until the test lets it."""

    def __init__(self, status: int, body: bytes, release: asyncio.Event):
        super().__init__(status, body, {})
        self._release = release

    async def __aenter__(self):
        await self._release.wait()
        return self


class _Feeds:
    """The host: a body per URL, and what it says to ``HEAD``."""

    def __init__(self, bodies: dict[str, bytes]):
        self.bodies = dict(bodies)
        self.calls: list[tuple[str, str]] = []
        self.kwargs: list[dict[str, Any]] = []
        # What HEAD answers; ``None`` is the honest answer.
        self.head_answer: Any = None
        self.get_status = 200
        self.hold: asyncio.Event | None = None

    def _record(self, method: str, url: str, kwargs: dict[str, Any]) -> None:
        self.calls.append((method, url))
        self.kwargs.append(kwargs)

    def get(self, url: str, **kwargs: Any):
        self._record("GET", url, kwargs)
        if self.hold is not None:
            return _Held(self.get_status, self.bodies[url], self.hold)
        return _Response(self.get_status, self.bodies[url], {})

    def head(self, url: str, **kwargs: Any):
        self._record("HEAD", url, kwargs)
        if isinstance(self.head_answer, BaseException):
            return _Failing(self.head_answer)
        if self.head_answer is not None:
            return self.head_answer
        return _Response(200, b"", {"Content-Length": str(len(self.bodies[url]))})

    def methods(self) -> list[str]:
        return [method for method, _url in self.calls]


async def _poll(session: _Feeds, country: str = "NO", **kwargs: Any):
    return await meteoalarm.MeteoAlarmProvider().async_fetch(
        session, {CONF_COUNTRY: country}, {}, **kwargs
    )


@pytest.fixture
def clock(monkeypatch):
    """The provider's monotonic clock, set by the test."""
    at = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(meteoalarm, "time", SimpleNamespace(monotonic=lambda: at.now))
    return at


# ── the gate ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_first_poll_downloads_and_asks_no_head():
    session = _Feeds({_NO: _norway()})
    assert await _poll(session)
    assert session.calls == [("GET", _NO)]


@pytest.mark.asyncio
async def test_an_unchanged_length_costs_a_head_and_no_download():
    session = _Feeds({_NO: _norway()})
    first = await _poll(session)
    second = await _poll(session)
    third = await _poll(session)
    assert session.methods() == ["GET", "HEAD", "HEAD"]
    assert first and first == second == third


@pytest.mark.asyncio
async def test_a_changed_length_downloads_and_the_new_body_is_what_is_kept():
    session = _Feeds({_NO: _norway()})
    assert await _poll(session)
    session.bodies[_NO] = _QUIET
    assert await _poll(session) == []
    assert await _poll(session) == []
    assert session.methods() == ["GET", "HEAD", "GET", "HEAD"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "answer",
    [
        _Response(200, b"", {}),  # no length
        _Response(200, b"", {"Content-Length": "chunked"}),
        _Response(200, b"", {"Content-Length": "-1"}),
        _Response(405, b"", {"Content-Length": str(len(_QUIET))}),
        _Response(304, b"", {"Content-Length": str(len(_QUIET))}),
        _Response(500, b"", {}),
        aiohttp.ClientConnectionError("refused"),
        TimeoutError(),
    ],
    ids=[
        "no length",
        "a length that is not a number",
        "a negative length",
        "405",
        "304",
        "500",
        "a failed connection",
        "a timeout",
    ],
)
async def test_a_head_that_does_not_vouch_for_the_body_downloads(answer):
    session = _Feeds({_NO: _QUIET})
    await _poll(session)
    session.head_answer = answer
    assert await _poll(session) == []
    assert session.methods() == ["GET", "HEAD", "GET"]


@pytest.mark.asyncio
async def test_the_head_carries_the_user_agent_a_timeout_and_follows_no_redirect():
    session = _Feeds({_NO: _QUIET})
    await _poll(session, user_agent="ua/1")
    await _poll(session, user_agent="ua/1")
    assert session.methods() == ["GET", "HEAD"]
    head = session.kwargs[1]
    assert head["headers"] == {"User-Agent": "ua/1"}
    assert head["allow_redirects"] is False
    assert head["timeout"].total == METEOALARM_HEAD_TIMEOUT


# ── the full refresh ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_feed_is_downloaded_whole_once_a_refresh_period_has_passed(clock):
    """A change that keeps its length is invisible to HEAD. The periodic
    download is what finds it."""
    body = b'{"warnings": [],  "note": "a"}'
    session = _Feeds({_NO: body})
    await _poll(session)
    clock.now += METEOALARM_FULL_REFRESH - 1
    await _poll(session)
    assert session.methods() == ["GET", "HEAD"]

    session.bodies[_NO] = body.replace(b'"a"', b'"b"')  # same length
    clock.now += 1
    await _poll(session)
    assert session.methods() == ["GET", "HEAD", "GET"]
    # The period runs from the download, so the next poll is a HEAD again.
    clock.now += 300
    await _poll(session)
    assert session.methods() == ["GET", "HEAD", "GET", "HEAD"]


@pytest.mark.asyncio
async def test_a_country_nobody_has_asked_for_in_a_refresh_period_is_let_go(clock):
    """A fully-mobile entry moves between countries, and an entry can be
    removed. Their bodies must not be kept for good."""
    session = _Feeds({_NO: _QUIET, _SE: _QUIET})
    await _poll(session, "NO")
    await _poll(session, "SE")
    kept = meteoalarm._shared_feeds(session).kept
    assert set(kept) == {"norway", "sweden"}

    clock.now += METEOALARM_FULL_REFRESH + 1
    await _poll(session, "SE")
    assert set(kept) == {"sweden"}


# ── one read per country ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_entries_asking_together_share_one_download():
    session = _Feeds({_NO: _norway()})
    session.hold = asyncio.Event()
    polls = [asyncio.create_task(_poll(session)) for _ in range(3)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    session.hold.set()
    results = await asyncio.gather(*polls)
    assert session.calls == [("GET", _NO)]
    assert results[0] and results[0] == results[1] == results[2]
    assert not meteoalarm._shared_feeds(session).inflight


@pytest.mark.asyncio
async def test_entries_on_different_countries_do_not_share():
    session = _Feeds({_NO: _QUIET, _SE: _QUIET})
    await asyncio.gather(_poll(session, "NO"), _poll(session, "SE"))
    assert sorted(session.calls) == [("GET", _NO), ("GET", _SE)]


@pytest.mark.asyncio
async def test_a_failed_read_fails_every_entry_waiting_on_it_and_is_not_kept():
    session = _Feeds({_NO: _QUIET})
    session.get_status = 503
    session.hold = asyncio.Event()
    polls = [asyncio.create_task(_poll(session)) for _ in range(2)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    session.hold.set()
    results = await asyncio.gather(*polls, return_exceptions=True)
    assert [type(result) for result in results] == [ProviderError, ProviderError]
    assert "HTTP 503" in str(results[0])
    assert session.calls == [("GET", _NO)]

    session.get_status, session.hold = 200, None
    assert await _poll(session) == []
    assert session.methods() == ["GET", "GET"]


@pytest.mark.asyncio
async def test_a_cancelled_first_caller_fails_its_waiters_for_this_cycle():
    session = _Feeds({_NO: _QUIET})
    session.hold = asyncio.Event()
    first = asyncio.create_task(_poll(session))
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    waiter = asyncio.create_task(_poll(session))
    await asyncio.sleep(0)
    first.cancel()
    with pytest.raises(ProviderError, match="cancelled"):
        await waiter
    with pytest.raises(asyncio.CancelledError):
        await first
    assert not meteoalarm._shared_feeds(session).inflight

    session.hold = None
    assert await _poll(session) == []


@pytest.mark.asyncio
async def test_a_failed_download_leaves_the_kept_body_for_the_next_head():
    session = _Feeds({_NO: _norway()})
    first = await _poll(session)
    session.head_answer = _Response(500, b"", {})
    session.get_status = 500
    with pytest.raises(ProviderError, match="HTTP 500"):
        await _poll(session)
    session.head_answer, session.get_status = None, 200
    assert await _poll(session) == first
    assert session.methods() == ["GET", "HEAD", "GET", "HEAD"]


# ── a body that is not a feed ──────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [b'{"warnings": [', b"\xff\xfe\xff", b'{"alerts": []}', b"[]"],
    ids=["cut short", "not text", "no warnings array", "not an object"],
)
async def test_a_body_that_does_not_read_as_a_feed_is_not_kept(body):
    """Kept, it would be replayed on every poll until its length changed."""
    session = _Feeds({_NO: body})
    with pytest.raises(ProviderError):
        await _poll(session)
    assert "norway" not in meteoalarm._shared_feeds(session).kept

    session.bodies[_NO] = json.dumps({"warnings": []}).encode()
    assert await _poll(session) == []
    assert session.methods() == ["GET", "GET"]
