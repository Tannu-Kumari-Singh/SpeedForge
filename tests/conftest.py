from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_speedforge_state_dir(tmp_path_factory, monkeypatch):
    """Ensure tests never write loopback adapter stats into real ~/.dual_dl/."""
    state_dir = tmp_path_factory.mktemp("speedforge_state")
    monkeypatch.setenv("SPEEDFORGE_STATE_DIR", str(state_dir))
    yield
