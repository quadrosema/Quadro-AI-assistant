# tests/conftest.py
"""
Session-level test configuration.

Sets a dummy GOOGLE_CLOUD_PROJECT env var before any test module is imported.
ChatGoogleGenerativeAI does NOT authenticate at __init__ time — it only touches
the network on the first .invoke() / .ainvoke() call.  Setting the env var is
enough to prevent a None project being passed to the constructor when core.graph
is imported at collection time.
"""

import os

# Must be set before any test module imports core.graph (which reads it at
# module level via config.settings.GOOGLE_CLOUD_PROJECT).
os.environ.setdefault("GOOGLE_CLOUD_PROJECT", "test-project-local")

import pytest


@pytest.fixture(autouse=True)
def isolated_control_settings(tmp_path, monkeypatch):
    """Legacy desktop scenarios run interactively; never read/write the user's mode.

    Background-specific scenarios explicitly enable protection. Every test gets
    its own settings path, including GUI controls and command persistence tests.
    """
    from core.control_policy import policy
    monkeypatch.setattr(policy, 'path', tmp_path / 'control_settings.json')
    monkeypatch.setattr(policy, '_enabled', False)
