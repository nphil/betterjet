"""Real Home Assistant test setup (the stub suite in ../tests is separate).

Runs on Home Assistant 2026.10 (``pytest-homeassistant-custom-component``) and
2026.11+ (``pytest-homeassistant``); the plugin registers itself through its
pytest entry point. Run with ``pytest -c tests_ha/pytest.ini`` from the
repository root.
"""

from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _custom_integrations(request: pytest.FixtureRequest) -> None:
    """Enable custom integrations; required on the old harness, a no-op on the new."""
    try:
        request.getfixturevalue("enable_custom_integrations")
    except pytest.FixtureLookupError:
        pass
