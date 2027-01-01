#!/usr/bin/env python3
"""Read-only sweep: which WMO sources can the provider read today?

    .venv/bin/python scripts/wmo_source_sweep.py               # every registry source
    .venv/bin/python scripts/wmo_source_sweep.py ph-pagasa-en za-saws-en
    .venv/bin/python scripts/wmo_source_sweep.py --json sweep.json   # every row

One poll per source with the integration's own provider
(``providers/wmo.py``), so the verdict is the one an entry on that source
gets, feed resolution, expiry filter and the #530 rule included. It needs
the project's virtualenv for that. Run it before a prerelease: a source that
cannot be read is an entry that shows unavailable, and the release note
should say so.

Each source lands in one of six rows:

    ok             a listed document was read
    empty          the index answered and lists nothing in force
    gone           every listed document answered 404 or 410
    unreadable     documents are listed, none could be read, and at least
                   one fetch failed: the poll fails (#530)
    index-failed   no feed could be read, so the poll fails before any
                   document is asked for
    index-timeout  the poll was still running after ``--timeout``; every one
                   so far was still reading feeds, and a ``listed`` above
                   zero on the row means it had reached the documents

Only ``unreadable`` is new with #530; before it those sources read as zero
alerts and a healthy update. Its first run, on 2026-12-31 over 140 sources,
found two: ``ph-pagasa-en`` (a broken certificate chain on the document
host) and ``za-saws-en`` (every link is ``http://`` and answers 521). The
provider has since asked a failed ``http://`` link again over ``https://``
(#539), which reads South Africa.

It asks little of the hosts. Once one of a source's documents has been read
the rest are not asked for, since one body settles the verdict. The provider
asks five at a time, so a source costs its feeds and one to five documents.
For an ``unreadable`` source that lists ``http://`` links, up to three are
asked for once more each way, so the row shows what both schemes answer.
Nothing is written upstream, and nothing here unless ``--json`` names
a file. Exits 0 whatever it finds and 2 when the registry cannot be read.

A verdict is one reading. On the first day five indexes timed out twice
running and one went from malformed to readable in fifteen minutes, so look
twice before acting on a row.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections import Counter
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import aiohttp

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from custom_components.cap_alerts.const import (
    CONF_SOURCE_ID,
    WMO_SOURCES_URL,
)
from custom_components.cap_alerts.providers import ProviderError
from custom_components.cap_alerts.providers.cap_content_cache import (
    CAPContentCache,
    Fetched,
)
from custom_components.cap_alerts.providers.wmo import (
    WMOProvider,
    authority_feed_url,
    fetch_wmo_sources,
)

UA = "cap_alerts-wmo-source-sweep/1 (read-only; github.com/seevee/cap_alerts)"

# Verdicts worth a line each in the report; ``ok`` and ``empty`` are counted.
_SHOWN = ("unreadable", "gone", "index-failed", "index-timeout")
_HTTPS_SAMPLE = 3


class _SweepCache(CAPContentCache):
    """A source's cache for one poll, counting how each document ended.

    Stops asking once a body has been read: the provider carries on with
    empty stand-ins, which parse as nothing. The provider asks a failed
    ``http://`` link again over ``https://`` (#539). That is the same
    document, so it is listed once and its second outcome stands.
    """

    def __init__(self) -> None:
        super().__init__()
        # One per document, as first asked.
        self.urls: list[str] = []
        self.read = False
        self.first_failure = ""
        # How each document ended, by its address without the scheme.
        self._ended: dict[str, str] = {}

    @property
    def failed(self) -> int:
        return sum(1 for ended in self._ended.values() if ended == "failed")

    @property
    def gone(self) -> int:
        return sum(1 for ended in self._ended.values() if ended == "gone")

    def _warn_once(self, url: str, msg: str, *args: object) -> None:
        """Keep the first failure's reason instead of logging each one."""
        text = msg % args
        if (
            not self.first_failure
            and " HTTP 404 " not in text
            and " HTTP 410 " not in text
        ):
            self.first_failure = text

    async def fetch(
        self, session: aiohttp.ClientSession, url: str, **kwargs: Any
    ) -> Fetched:
        address = url.partition("://")[2]
        if address not in self._ended:
            self.urls.append(url)
        if self.read:
            return Fetched("", False)
        fetched = await super().fetch(session, url, **kwargs)
        if fetched.body is not None:
            self.read = True
            self._ended[address] = "read"
        else:
            self._ended[address] = "failed" if fetched.failed else "gone"
        return fetched


@dataclass
class Row:
    """One source's poll."""

    source_id: str
    verdict: str
    listed: int = 0
    failed: int = 0
    gone: int = 0
    # Links first asked over http://. Once a body has come over https the
    # provider asks that host's other links over https first, so for a source
    # that was read this counts only the ones before it.
    http_links: int = 0
    reason: str = ""
    # (over http, over https) for up to three links of an unreadable source.
    https_retry: list[tuple[str, str]] = field(default_factory=list)


async def _status(session: aiohttp.ClientSession, url: str, timeout: float) -> str:
    try:
        async with session.get(
            url,
            headers={"User-Agent": UA},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as resp:
            return str(resp.status)
    except (TimeoutError, aiohttp.ClientError) as err:
        return type(err).__name__


async def sweep_source(
    session: aiohttp.ClientSession,
    source_id: str,
    registry: Any,
    *,
    timeout: float,
) -> Row:
    """Poll one source as an entry would and say how it ended."""
    cache = _SweepCache()
    provider = WMOProvider()
    # The registry was read once for the whole sweep; without this every
    # source's poll would download it again.
    provider._authority_url = authority_feed_url(registry, source_id)
    provider._authority_source = source_id
    reason = ""
    try:
        async with asyncio.timeout(timeout):
            await provider.async_fetch(
                session,
                {CONF_SOURCE_ID: source_id},
                {},
                cap_content_cache=cache,
                user_agent=UA,
            )
    except ProviderError as err:
        # A feed failure is raised before any document is asked for.
        verdict = "unreadable" if cache.urls else "index-failed"
        reason = cache.first_failure or str(err)
    except TimeoutError:
        verdict = "index-timeout"
    else:
        if cache.read:
            verdict = "ok"
        elif cache.urls:
            verdict = "gone"
        else:
            verdict = "empty"

    http = [url for url in cache.urls if url.startswith("http://")]
    row = Row(
        source_id,
        verdict,
        listed=len(cache.urls),
        failed=cache.failed,
        gone=cache.gone,
        http_links=len(http),
        reason=reason,
    )
    if verdict == "unreadable":
        for url in http[:_HTTPS_SAMPLE]:
            row.https_retry.append(
                (
                    await _status(session, url, timeout),
                    await _status(session, "https://" + url[7:], timeout),
                )
            )
    return row


async def sweep(
    session: aiohttp.ClientSession,
    source_ids: Sequence[str],
    registry: Any,
    *,
    workers: int = 10,
    timeout: float = 60.0,
) -> list[Row]:
    """Every source's row, in the order given."""
    semaphore = asyncio.Semaphore(workers)

    async def _one(source_id: str) -> Row:
        async with semaphore:
            return await sweep_source(session, source_id, registry, timeout=timeout)

    return list(await asyncio.gather(*[_one(source_id) for source_id in source_ids]))


def report(rows: Sequence[Row]) -> str:
    """The counts, then one line per source that is not simply fine."""
    counts = Counter(row.verdict for row in rows)
    lines = [
        f"sources {len(rows)}: "
        + ", ".join(f"{verdict} {n}" for verdict, n in sorted(counts.items()))
    ]
    for verdict in _SHOWN:
        for row in rows:
            if row.verdict != verdict:
                continue
            line = f"{verdict:13} {row.source_id:22}"
            if row.listed:
                line += f" listed {row.listed}, failed {row.failed}, gone {row.gone}"
            if row.http_links:
                line += f", http links {row.http_links}"
            if row.https_retry:
                pairs = ", ".join(f"{a} -> {b}" for a, b in row.https_retry)
                line += f", over https: {pairs}"
            if row.reason:
                line += f" | {row.reason[:160]}"
            lines.append(line)
    return "\n".join(lines)


async def _registry(session: aiohttp.ClientSession) -> Any | None:
    try:
        async with session.get(WMO_SOURCES_URL, headers={"User-Agent": UA}) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)
    except (TimeoutError, aiohttp.ClientError, ValueError):
        return None


async def _run(args: argparse.Namespace) -> int:
    client_timeout = aiohttp.ClientTimeout(total=args.timeout)
    async with aiohttp.ClientSession(timeout=client_timeout) as session:
        registry = await _registry(session)
        if registry is None:
            print("the registry could not be read", file=sys.stderr)
            return 2
        source_ids = args.sources or [
            source_id
            for source_id, _ in await fetch_wmo_sources(session, user_agent=UA)
        ]
        if not source_ids:
            # The second read of the registry failed; zero rows would look
            # like a clean run.
            print("the registry lists no sources", file=sys.stderr)
            return 2
        rows = await sweep(
            session,
            source_ids,
            registry,
            workers=args.workers,
            timeout=args.timeout,
        )
    print(report(rows))
    if args.json:
        args.json.write_text(json.dumps([asdict(row) for row in rows], indent=1) + "\n")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Poll WMO sources as an entry would and report which can be read."
    )
    parser.add_argument(
        "sources", nargs="*", help="source ids (default: every registry source)"
    )
    parser.add_argument(
        "--workers", type=int, default=10, help="sources polled at once"
    )
    parser.add_argument(
        "--timeout", type=float, default=60.0, help="seconds for one source's feeds"
    )
    parser.add_argument("--json", type=Path, help="write every row to this file")
    args = parser.parse_args()
    # The provider and the cache log each failure; the report carries them.
    logging.basicConfig(level=logging.CRITICAL)
    return asyncio.run(_run(args))


if __name__ == "__main__":
    sys.exit(main())
