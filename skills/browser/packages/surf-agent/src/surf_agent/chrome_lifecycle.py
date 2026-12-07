from __future__ import annotations

import contextlib
import fcntl
import os
import shlex
import threading
from pathlib import Path
from typing import Callable, Iterator, Protocol, Sequence

from .errors import SurfAgentError
from .processes import iter_process_args


# Per thread, how deep it holds each lock file. Module-wide, not per coordinator: every
# SurfAgent builds its own, and a second flock() of the file in one process would wait on
# the first forever.
_held_locks = threading.local()


class CookieImportRunner(Protocol):
    def run(self, force: bool) -> object: ...


class ChromeLifecycleCoordinator:
    """Coordinates cookie import and destination launches under one lock."""

    def __init__(
        self,
        *,
        destination_root: Path,
        state_root: Path,
        importer: CookieImportRunner | None = None,
        process_inspector: Callable[[Path], bool] | None = None,
    ) -> None:
        self.destination_root = destination_root
        self.state_root = state_root
        self.importer = importer
        self.process_inspector = process_inspector or (lambda _path: False)

    @property
    def lock_file(self) -> Path:
        return self.state_root / "chrome-lifecycle.lock"

    @contextlib.contextmanager
    def launch_guard(self, *, health_check: Callable[[], bool]) -> Iterator[None]:
        """Serialize a destination launch and preflight only when it is needed."""
        with self.locked():
            if health_check():
                yield
                return
            self._import_if_configured(force=False)
            # Another process may have completed startup while this caller waited.
            if health_check():
                yield
                return
            yield

    # Kept as the narrow callback seam used by LocalBridgeClient.
    startup_guard = launch_guard

    def import_now(self) -> object:
        """Force an explicit import while the same launch lock is held."""
        with self.locked():
            return self._import_if_configured(force=True, required=True)

    def _import_if_configured(self, *, force: bool, required: bool = False) -> object | None:
        if self.importer is None:
            if required:
                raise SurfAgentError("no cookie source is configured; run `Browser().set_cookie_source(...)` first")
            return None
        # Check while holding the lifecycle lock. CookieImporter checks again before
        # mutation, so an external launch between these checks still fails closed.
        if self.process_inspector(self.destination_root):
            raise SurfAgentError("destination Surf browser profile is active; cannot refresh cookies before startup")
        return self.importer.run(force=force)

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the lifecycle lock; a thread holding it already, through any coordinator, re-enters."""
        if not hasattr(_held_locks, "depths"):
            _held_locks.depths = {}
        depths: dict[Path, int] = _held_locks.depths
        # Resolved: coordinators may name one file through a symlink or a relative path.
        lock_file = self.lock_file.resolve()
        if depths.get(lock_file):
            depths[lock_file] += 1
            try:
                yield
            finally:
                depths[lock_file] -= 1
            return
        descriptor = self._acquire_lock()
        depths[lock_file] = 1
        try:
            yield
        finally:
            del depths[lock_file]
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    def _acquire_lock(self) -> int:
        with contextlib.ExitStack() as on_failure:
            try:
                self.state_root.mkdir(parents=True, exist_ok=True)
                descriptor = os.open(self.lock_file, os.O_CREAT | os.O_RDWR, 0o600)
                # Closed on any failure, an interrupted wait for the lock included.
                on_failure.callback(os.close, descriptor)
                fcntl.flock(descriptor, fcntl.LOCK_EX)
            except OSError as exc:
                raise SurfAgentError(f"could not acquire browser lifecycle lock: {exc}") from exc
            on_failure.pop_all()
        return descriptor


def browser_executable_family(executable: str | None) -> str | None:
    if not executable:
        return None
    try:
        name = Path(shlex.split(executable)[0]).name.lower()
    except (IndexError, ValueError):
        return None
    # Linux names come from PATH; the spaced names are macOS app-bundle executables.
    if name in {"google-chrome", "google-chrome-stable", "google-chrome-beta", "google-chrome-unstable", "chrome", "google chrome"}:
        return "chrome"
    if name in {"chromium", "chromium-browser"}:
        return "chromium"
    if "brave" in name:
        return "brave"
    if name in {"microsoft-edge", "microsoft-edge-stable", "microsoft-edge-beta", "microsoft-edge-dev", "microsoft edge"}:
        return "edge"
    return None


def find_active_chrome_roots(profile_dir: Path, *, process_args: Callable[[], Sequence[tuple[int, Sequence[str]]]] | None = None) -> list[int]:
    """Find any browser root using exactly this resolved user-data root."""
    wanted = profile_dir.expanduser().resolve(strict=False)
    inspector = process_args or iter_process_args
    found: list[int] = []
    for pid, args in inspector():
        if pid == os.getpid() or not args or any(argument.startswith("--type=") for argument in args):
            continue
        value = _option_value(args, "--user-data-dir")
        if value is None:
            continue
        try:
            candidate = Path(value).expanduser().resolve(strict=False)
        except OSError:
            continue
        if candidate == wanted:
            found.append(pid)
    return found


def _option_value(args: Sequence[str], option: str) -> str | None:
    for index, argument in enumerate(args):
        if argument == option and index + 1 < len(args):
            return str(args[index + 1])
        if argument.startswith(f"{option}="):
            return argument.split("=", 1)[1]
    return None
