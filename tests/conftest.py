"""Shared test fixtures."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Self

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent

# Runs before the integration is imported, here and in every test file.
# ``custom_components.cap_alerts`` must resolve to the real package so HA's
# integration loader can set up config entries in the lifecycle tests. The
# plugin ships its own ``testing_config/custom_components`` REGULAR package,
# which shadows the repo's namespace package regardless of sys.path order, and
# HA's loader discovers integrations by iterating ``custom_components.__path__``
# — so extend that path with the repo's directory.
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
import custom_components  # noqa: E402

_repo_cc = str(_REPO_ROOT / "custom_components")
if _repo_cc not in custom_components.__path__:
    custom_components.__path__.append(_repo_cc)

from custom_components.cap_alerts.conventions import register_source  # noqa: E402
from custom_components.cap_alerts.model import CAPAlert  # noqa: E402
from custom_components.cap_alerts.providers import (  # noqa: E402
    PROVIDER_IDS,
    get_provider,
)

# Put every shipped source's rows into force, the way the coordinator does when
# it builds a provider. Tests that normalize an alert without ever building one
# would otherwise see the empty row for its source.
for _provider_id in PROVIDER_IDS:
    register_source(get_provider(_provider_id).conventions)


def make_alert(**overrides: Any) -> CAPAlert:
    """Build a CAPAlert with sensible defaults for tests."""
    defaults: dict[str, Any] = {
        "id": "test-1",
        "event": "Severe Thunderstorm Warning",
        "msg_type": "Alert",
        "severity": "Severe",
        "headline": "headline",
        "description": "body",
        "area_desc": "Somewhere",
        "expires": "2099-01-01T00:00:00+00:00",
        "provider": "nws",
    }
    defaults.update(overrides)
    return CAPAlert(**defaults)


@pytest.fixture
def alert_factory():
    return make_alert


@pytest.fixture(autouse=True)
def skip_scope_validation(request, monkeypatch):
    """Stub the config flow's scope check (issue #131) unless a test wants it.

    The check is one live request per scope-bearing form submission, so leaving
    it armed would put every config-flow test on the network. Tests that are
    *about* validation ask for the real thing with
    ``@pytest.mark.validate_scope``.
    """
    if "validate_scope" in request.keywords:
        return
    from custom_components.cap_alerts.flows.common import ScopedEntryFlowMixin

    async def _skip(self, data):
        return None

    monkeypatch.setattr(ScopedEntryFlowMixin, "_async_validate_scope", _skip)


# ---------------------------------------------------------------------------
# Stub HTTP session for provider tests
# ---------------------------------------------------------------------------


class _StubResponse:
    """Minimal aiohttp-compatible response for testing."""

    def __init__(
        self, status: int, body: str | bytes, headers: dict[str, str] | None = None
    ) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {}

    async def text(self) -> str:
        # A bytes body decodes strictly as UTF-8, what aiohttp does for a
        # response with no charset in Content-Type, so a test can serve a body
        # in another encoding and see the real UnicodeDecodeError (#371).
        if isinstance(self._body, bytes):
            return self._body.decode("utf-8")
        return self._body

    async def json(self, **kwargs: Any) -> Any:
        import json

        return json.loads(self._body)

    async def read(self) -> bytes:
        return self._body if isinstance(self._body, bytes) else self._body.encode()

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, *args: object) -> None:
        pass


class _ErrorContext:
    """Context manager that raises an exception on enter."""

    def __init__(self, exc: Exception) -> None:
        self._exc = exc

    async def __aenter__(self) -> Self:
        raise self._exc

    async def __aexit__(self, *args: object) -> None:
        pass


class StubSession:
    """Stub aiohttp ClientSession for hermetic tests.

    ``responses`` maps URL → one of:
    - ``str``: body with status 200
    - ``(int, str)`` or ``(int, str, dict)``: explicit (status, body[, response
      headers])
    - ``callable``: zero-arg factory; the returned exception is raised on enter
    - ``list``: a per-call sequence of any of the above; successive GETs of the
      same URL consume the next element, and the last element repeats once the
      sequence is exhausted (models retry/transient-failure scenarios)
    """

    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses
        self._seq_index: dict[str, int] = {}
        self.requested: list[str] = []
        # Request headers per call, parallel to ``requested`` (None when the
        # caller sent none) — lets conditional-GET tests assert If-None-Match.
        self.request_headers: list[dict[str, str] | None] = []
        # Request timeout per call, likewise parallel (the aiohttp
        # ``ClientTimeout`` object, or None) — lets per-caller timeout tests
        # assert what reached the session.
        self.request_timeouts: list[Any] = []
        # ``allow_redirects`` per call, likewise parallel (None when the
        # caller left aiohttp's default) — the stub never follows one either
        # way; a 3xx entry is served as given.
        self.request_allow_redirects: list[bool | None] = []

    def get(self, url: str, **kwargs: Any) -> Any:
        self.requested.append(url)
        self.request_headers.append(kwargs.get("headers"))
        self.request_timeouts.append(kwargs.get("timeout"))
        self.request_allow_redirects.append(kwargs.get("allow_redirects"))
        value = self._responses.get(url)
        if isinstance(value, list):
            idx = min(self._seq_index.get(url, 0), len(value) - 1) if value else 0
            self._seq_index[url] = self._seq_index.get(url, 0) + 1
            value = value[idx] if value else None
        return self._materialize(value)

    @staticmethod
    def _materialize(value: Any) -> Any:
        if value is None:
            return _StubResponse(404, "")
        if callable(value):
            return _ErrorContext(value())
        if isinstance(value, tuple):
            return _StubResponse(*value)
        return _StubResponse(200, str(value))
