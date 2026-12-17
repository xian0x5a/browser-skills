from __future__ import annotations

import json
from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def isolate_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Keep pytest runs independent of user surf-agent config."""
    import surf_agent.runtime as runtime

    monkeypatch.setattr(runtime, "config_file", lambda: tmp_path / "config.json")


@pytest.fixture(autouse=True)
def isolate_emission_baselines(monkeypatch: pytest.MonkeyPatch) -> None:
    """Baselines live for the whole process; tests reuse thread names."""
    import surf_agent.thread as thread

    monkeypatch.setattr(thread, "_baselines", {})


@pytest.fixture(autouse=True)
def close_sync_runtime_loops():
    """Close the event loops SyncRuntime opened during the test."""
    from runtime_driver import open_runners

    yield
    while open_runners:
        open_runners.pop().close()


@pytest.fixture
def launch(tmp_path):
    """Start a headless runtime on a fresh profile, optionally holding saved preferences.

    Shared by the live Patchright tests; a module that needs another kind of runtime
    defines its own `launch`, which overrides this one.
    """
    from runtime_driver import SyncRuntime
    from surf_agent.backends.patchright.bridge import PatchrightRuntime

    runtimes: list[SyncRuntime] = []

    def start(preferences: dict | None = None) -> SyncRuntime:
        profile = tmp_path / "profile"
        if preferences is not None:
            (profile / "Default").mkdir(parents=True)
            (profile / "Default" / "Preferences").write_text(json.dumps(preferences))
        runtime = SyncRuntime(PatchrightRuntime(profile_dir=profile, headless=True))
        runtimes.append(runtime)
        return runtime

    try:
        yield start
    finally:
        for runtime in runtimes:
            runtime.stop()
