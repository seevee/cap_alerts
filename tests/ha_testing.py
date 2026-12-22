"""Home Assistant's test helpers, from whichever package this run installed.

Two packages ship them and they cannot be installed together:

- ``pytest-homeassistant``, published by Home Assistant itself in lockstep
  with core. Its first release is for 2026.11, and it is what
  ``requirements_test.txt`` pins.
- ``pytest-homeassistant-custom-component``, retired in November 2026. It is
  the only one with a release for the floor in ``hacs.json`` (2026.9), so the
  floor job in ``ci.yml`` still installs it.

The helpers have the same names in both. Test files import them from here so
that one suite runs under either, and this module is the only place that names
a package. It goes when the floor reaches 2026.11: the imports then name
``pytest_homeassistant`` directly.

The choice is made on which package is installed, not by catching an
``ImportError``, so a helper that fails to import says so.
"""

from __future__ import annotations

from importlib.util import find_spec

if find_spec("pytest_homeassistant") is not None:
    from pytest_homeassistant.common import (
        MockConfigEntry,
        MockModule,
        MockPlatform,
        async_capture_events,
        async_fire_time_changed,
        mock_config_flow,
        mock_integration,
        mock_platform,
        mock_restore_cache_with_extra_data,
    )
    from pytest_homeassistant.components.diagnostics import (
        get_diagnostics_for_config_entry,
    )
    from pytest_homeassistant.test_util.aiohttp import AiohttpClientMockResponse
else:
    from pytest_homeassistant_custom_component.common import (
        MockConfigEntry,
        MockModule,
        MockPlatform,
        async_capture_events,
        async_fire_time_changed,
        mock_config_flow,
        mock_integration,
        mock_platform,
        mock_restore_cache_with_extra_data,
    )
    from pytest_homeassistant_custom_component.components.diagnostics import (
        get_diagnostics_for_config_entry,
    )
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMockResponse,
    )

__all__ = [
    "AiohttpClientMockResponse",
    "MockConfigEntry",
    "MockModule",
    "MockPlatform",
    "async_capture_events",
    "async_fire_time_changed",
    "get_diagnostics_for_config_entry",
    "mock_config_flow",
    "mock_integration",
    "mock_platform",
    "mock_restore_cache_with_extra_data",
]
