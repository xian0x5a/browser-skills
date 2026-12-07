from __future__ import annotations

from pathlib import Path
import fcntl
import multiprocessing
import os
import subprocess
import sys
import threading

import pytest

from surf_agent.chrome_lifecycle import ChromeLifecycleCoordinator, browser_executable_family, find_active_chrome_roots
from surf_agent.errors import SurfAgentError


class Importer:
    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[bool] = []
        self.fail = fail

    def run(self, force: bool) -> object:
        self.calls.append(force)
        if self.fail:
            raise SurfAgentError("import failed")
        return object()


def test_startup_imports_before_launch_and_failure_prevents_launch(tmp_path: Path) -> None:
    importer = Importer()
    launched: list[bool] = []
    coordinator = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=tmp_path / "state", importer=importer)
    with coordinator.startup_guard(health_check=lambda: False):
        launched.append(True)
    assert importer.calls == [False]
    assert launched == [True]

    failed = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile2", state_root=tmp_path / "state", importer=Importer(fail=True))
    with pytest.raises(SurfAgentError):
        with failed.startup_guard(health_check=lambda: False):
            launched.append(True)
    assert launched == [True]


def test_healthy_bridge_rechecks_without_double_import(tmp_path: Path) -> None:
    importer = Importer()
    coordinator = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=tmp_path / "state", importer=importer)
    with coordinator.startup_guard(health_check=lambda: True):
        pass
    assert importer.calls == []


def test_generic_process_discovery_matches_resolved_user_data_dir() -> None:
    profile = Path("/tmp/surf-profile").resolve()
    processes = [
        (10, ["chrome", f"--user-data-dir={profile}"]),
        (11, ["chrome", "--type=renderer", f"--user-data-dir={profile}"]),
        (12, ["chrome", "--user-data-dir", "/tmp/other"]),
    ]
    assert find_active_chrome_roots(profile, process_args=lambda: processes) == [10]


def test_explicit_import_is_serialized_and_rechecks_destination_activity(tmp_path: Path) -> None:
    importer = Importer()
    inspections: list[Path] = []
    coordinator = ChromeLifecycleCoordinator(
        destination_root=tmp_path / "profile",
        state_root=tmp_path / "state",
        importer=importer,
        process_inspector=lambda path: inspections.append(path) or False,
    )

    coordinator.import_now()

    assert importer.calls == [True]
    assert inspections == [tmp_path / "profile"]


def test_executable_family_is_derived_or_unprovable() -> None:
    assert browser_executable_family(None) is None
    assert browser_executable_family("/usr/bin/google-chrome") == "chrome"
    assert browser_executable_family("/usr/bin/chromium") == "chromium"
    assert browser_executable_family("/opt/custom-browser") is None


def test_executable_family_recognizes_macos_app_bundles() -> None:
    bundles = {
        "'/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'": "chrome",
        "'/Applications/Chromium.app/Contents/MacOS/Chromium'": "chromium",
        "'/Applications/Brave Browser.app/Contents/MacOS/Brave Browser'": "brave",
        "'/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge'": "edge",
    }
    for executable, family in bundles.items():
        assert browser_executable_family(executable) == family


def test_live_process_discovery_keeps_user_data_dir_with_spaces(tmp_path: Path) -> None:
    # macOS profiles live under "Application Support"; a listing that re-splits a
    # joined command line on spaces would never match them.
    profile = tmp_path / "Application Support" / "surf-agent" / "profiles" / "chrome"
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", f"--user-data-dir={profile}"])
    try:
        assert child.pid in find_active_chrome_roots(profile)
    finally:
        child.kill()
        child.wait()


def _hold_lifecycle_lock(lock_file: str, ready: multiprocessing.Queue, release: multiprocessing.Event) -> None:
    descriptor = os.open(lock_file, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        ready.put(True)
        release.wait(5)
    finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
        os.close(descriptor)


def test_interprocess_lock_serializes_import_and_second_health_recheck_avoids_duplicate_launch(tmp_path: Path) -> None:
    importer = Importer()
    coordinator = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=tmp_path / "state", importer=importer)
    coordinator.state_root.mkdir()
    # Fork, not macOS's default spawn: a spawned child re-imports this test module by
    # a name that --import-mode=importlib does not put on sys.path.
    context = multiprocessing.get_context("fork")
    ready: multiprocessing.Queue = context.Queue()
    release = context.Event()
    holder = context.Process(target=_hold_lifecycle_lock, args=(str(coordinator.lock_file), ready, release))
    holder.start()
    assert ready.get(timeout=2) is True
    entered = threading.Event()

    def launch() -> None:
        with coordinator.launch_guard(health_check=lambda: False):
            entered.set()

    contender = threading.Thread(target=launch)
    contender.start()
    assert entered.wait(0.05) is False
    release.set()
    contender.join(timeout=2)
    holder.join(timeout=2)
    assert entered.is_set()
    assert importer.calls == [False]

    health = iter([False, True, True])
    launched: list[bool] = []
    with coordinator.launch_guard(health_check=lambda: next(health)):
        # LocalBridgeClient performs this final health recheck while the guard holds.
        if not next(health):
            launched.append(True)
    assert importer.calls == [False, False]
    assert launched == []


@pytest.mark.parametrize("guard", ["locked", "launch_guard"])
def test_oserror_from_the_guarded_code_is_not_reported_as_a_lock_failure(tmp_path: Path, guard: str) -> None:
    coordinator = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=tmp_path / "state")
    failure = PermissionError(13, "Permission denied", "patchright-bridge.log")
    context = coordinator.locked() if guard == "locked" else coordinator.launch_guard(health_check=lambda: False)

    with pytest.raises(OSError) as raised:
        with context:
            raise failure

    assert raised.value is failure


def test_failure_to_acquire_the_lock_is_reported_as_a_lock_failure(tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    coordinator = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=blocker / "state")

    with pytest.raises(SurfAgentError, match="could not acquire browser lifecycle lock"):
        with coordinator.locked():
            pytest.fail("the lock cannot be held when its directory cannot be created")


def test_locked_is_reentrant_across_coordinators_sharing_a_lock_file(tmp_path: Path) -> None:
    entered: list[str] = []

    def nest() -> None:
        outer = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=tmp_path / "state")
        inner = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=tmp_path / "state")
        with outer.locked():
            with inner.locked():
                entered.append("inner")

    worker = threading.Thread(target=nest, daemon=True)
    worker.start()
    # A second flock() of the same file waits on the first forever; the join keeps that a failure.
    worker.join(timeout=5)

    assert not worker.is_alive(), "a second coordinator's locked() blocked inside the first's"
    assert entered == ["inner"]


@pytest.mark.parametrize("spelling", ["symlink", "relative"])
def test_locked_is_reentrant_when_state_roots_spell_one_directory_differently(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    real = tmp_path / "state"
    real.mkdir()
    if spelling == "symlink":
        other = tmp_path / "link"
        other.symlink_to(real)
    else:
        monkeypatch.chdir(tmp_path)
        other = Path("state")
    entered: list[str] = []

    def nest() -> None:
        outer = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=real)
        inner = ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=other)
        with outer.locked():
            with inner.locked():
                entered.append("inner")

    worker = threading.Thread(target=nest, daemon=True)
    worker.start()
    worker.join(timeout=5)

    assert not worker.is_alive(), "locked() blocked on a lock file this thread already holds under another spelling"
    assert entered == ["inner"]


def test_another_thread_waits_until_the_outer_lock_is_released(tmp_path: Path) -> None:
    def coordinator() -> ChromeLifecycleCoordinator:
        return ChromeLifecycleCoordinator(destination_root=tmp_path / "profile", state_root=tmp_path / "state")

    inner_released = threading.Event()
    release_outer = threading.Event()
    other_entered = threading.Event()

    def holder() -> None:
        with coordinator().locked():
            with coordinator().locked():
                pass
            inner_released.set()
            release_outer.wait(timeout=10)

    def other() -> None:
        with coordinator().locked():
            other_entered.set()

    holding = threading.Thread(target=holder, daemon=True)
    holding.start()
    # Never set on current code, where the nested locked() blocks the holder.
    assert inner_released.wait(timeout=5), "the nested locked() never returned"
    waiting = threading.Thread(target=other, daemon=True)
    waiting.start()
    # Leaving the nested block must not release the lock the outer block still holds.
    assert not other_entered.wait(timeout=0.5), "another thread entered while the outer lock was held"
    release_outer.set()
    assert other_entered.wait(timeout=5), "another thread never got the lock after the outer release"
    holding.join(timeout=5)
    waiting.join(timeout=5)
