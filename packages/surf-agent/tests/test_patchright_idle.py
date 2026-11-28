from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

from runtime_driver import SyncRuntime
from surf_agent.backends.patchright.bridge import PatchrightRuntime


class Page:
    def __init__(self) -> None:
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def is_closed(self) -> bool:
        return self.closed


class NoTabsSession:
    """A browser CDP session over the fake pages, which Chrome would not list as tabs."""

    def on(self, event, handler) -> None:
        pass

    def send(self, method, params=None):
        if method == "Target.setDiscoverTargets":
            return {}
        assert method == "Target.getTargets", method
        return {"targetInfos": []}

    def detach(self) -> None:
        pass


class Context:
    def __init__(self, pages: list[Page]) -> None:
        self.pages = pages
        self.closed = False
        self.browser = SimpleNamespace(new_browser_cdp_session=NoTabsSession)

    def new_page(self):
        raise AssertionError("closing a thread must not open a page")

    def close(self) -> None:
        self.closed = True

    def on(self, event: str, handler) -> None:
        pass


def test_patchright_launch_is_windowless_with_patchrights_own_flags(monkeypatch, tmp_path: Path) -> None:
    from surf_agent.backends.patchright import bridge

    captured_with: dict[str, object] = {}
    launch_options: dict[str, object] = {}
    patchright_flags = [
        "--disable-field-trial-config",
        "--disable-features=AcceptCHFrame",
        "--password-store=basic",
        "--use-mock-keychain",
        "--disable-sync",
        f"--user-data-dir={tmp_path / 'chrome'}",
        "--remote-debugging-pipe",
        "about:blank",
    ]

    async def capture(chromium, **options):
        captured_with.update(options)
        return patchright_flags

    class Chromium:
        async def launch_persistent_context(self, **kwargs):
            launch_options.update(kwargs)
            return Context([])

    class Playwright:
        chromium = Chromium()

    class Manager:
        async def __aenter__(self):
            return Playwright()

        async def __aexit__(self, *_args):
            return None

    monkeypatch.setattr(bridge, "async_playwright", Manager)
    monkeypatch.setattr(bridge, "capture_default_args", capture)
    runtime = SyncRuntime(PatchrightRuntime(
        profile_dir=tmp_path / "chrome",
        disk_cache_dir=tmp_path / "cache",
        app_id="surf-agent",
    ))
    try:
        runtime._run(runtime._start_async())
    finally:
        runtime.stop()

    shared = {
        "user_data_dir": str(tmp_path / "chrome"),
        "headless": False,
        "no_viewport": True,
        "color_scheme": "null",
        "chromium_sandbox": True,
    }
    assert captured_with == shared
    assert launch_options == {
        **shared,
        "channel": "chrome",
        # Patchright skips its first-page wait only when it adds no args of its own.
        "ignore_default_args": True,
        "timeout": bridge.LAUNCH_TIMEOUT_MS,
        "args": [
            "--disable-field-trial-config",
            "--disable-features=AcceptCHFrame,OptimizationGuideModelExecution",
            "--disable-sync",
            f"--user-data-dir={tmp_path / 'chrome'}",
            "--remote-debugging-pipe",
            "--class=surf-agent",
            "--name=surf-agent",
            "--no-startup-window",
            "--allow-browser-signin=false",
            f"--disk-cache-dir={tmp_path / 'cache'}",
        ],
    }


def test_patchright_requests_shutdown_only_after_final_close_response() -> None:
    page = Page()
    context = Context([page])
    runtime = SyncRuntime(PatchrightRuntime(profile_dir=Path("/tmp/patchright-idle")))
    runtime.browser_or_context = context
    runtime.pages["thread"] = __import__("surf_agent.backends.bridge_common", fromlist=["PageSlot"]).PageSlot(page=page, page_id=1, target_id="page-target")

    assert runtime.call("close", {"thread": "thread"}) == "closed\n"
    assert runtime.shutdown_requested is False
    runtime.after_response("close")
    assert runtime.shutdown_requested is True
    assert runtime.finish_response("close") is True
    assert runtime.browser_or_context is None


def test_patchright_final_close_keeps_bridge_when_visible_page_remains() -> None:
    page = Page()
    context = Context([page])
    runtime = SyncRuntime(PatchrightRuntime(profile_dir=Path("/tmp/patchright-idle")))
    runtime.browser_or_context = context
    runtime.pages["thread"] = __import__("surf_agent.backends.bridge_common", fromlist=["PageSlot"]).PageSlot(page=page, page_id=1, target_id="page-target")

    runtime.call("close", {"thread": "thread"})
    context.pages.append(Page())
    runtime.after_response("close")

    assert runtime.shutdown_requested is False
    assert runtime.finish_response("close") is False
    assert context.closed is False


def test_closed_context_recovery_requests_fresh_bridge_restart_without_direct_relaunch() -> None:
    from surf_agent.backends.patchright.bridge import CONTEXT_RESTART_REQUIRED

    runtime = SyncRuntime(PatchrightRuntime(profile_dir=Path("/tmp/patchright-recovery")))
    events: list[str] = []

    async def stop() -> str:
        events.append("stopped")
        runtime.manager = None
        runtime.browser_or_context = None
        return "stopped\n"

    async def start() -> None:
        events.append("relaunched")

    runtime._stop_async = stop
    runtime._start_async = start
    with __import__("pytest").raises(RuntimeError, match=CONTEXT_RESTART_REQUIRED):
        runtime._run(runtime._restart_closed_context())

    assert events == ["stopped"]
    assert runtime.finish_response("open") is True
