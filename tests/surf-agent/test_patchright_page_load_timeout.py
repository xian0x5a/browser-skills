"""open() and back() onto a page that stalls end in action_timeout and leave the thread usable (issues #103, #109, #110)."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.metadata
import json
import os
import threading
import time
import types
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from packaging.version import Version

from runtime_driver import SyncRuntime
from surf_agent.backends.bridge_common import BridgeCodedError
from surf_agent.backends.patchright.bridge import STOP_LOADING_TIMEOUT_S, PatchrightRuntime
from surf_agent.errors import ErrorCode

PAGE_LOAD_TIMEOUT_MS = 2_000
# Past the page-load timeout, for the bridge's own bookkeeping around it.
SLACK_S = 1.5
# The server holds a stalled response for this long at most; teardown releases it sooner.
STALL_LIMIT_S = 30.0
# A follow-up call after a timed-out load must answer promptly, not wait for the stalled load.
FOLLOW_UP_TIMEOUT_S = 2.0

PAGE = b"<title>Page</title><body>Page body</body>"
LINK_TO_NO_CONTENT_PAGE = (
    b'<title>Page</title><body><a id="no-content" href="/no-content">No content</a></body>'
)

live_only = pytest.mark.skipif(
    os.environ.get("SURF_TEST_LIVE_PATCHRIGHT") != "1",
    reason="requires installed Chrome and Patchright; set SURF_TEST_LIVE_PATCHRIGHT=1",
)


def _patchright_older_than(minimum: str) -> bool:
    try:
        installed = importlib.metadata.version("patchright")
    except importlib.metadata.PackageNotFoundError:
        return False
    return Version(installed) < Version(minimum)


class StallingSite:
    """A local site whose /target page stalls on demand: before its headers or after its first chunk."""

    def __init__(self) -> None:
        self.stall: str | None = None
        self.stall_only_first = False
        self.release = threading.Event()
        self.target_requests = 0
        self.no_content_requests = 0
        self.other_requests = 0
        self.first_target_request = threading.Event()
        self.first_no_content_request = threading.Event()
        self._lock = threading.Lock()
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/no-content":
                    with site._lock:
                        site.no_content_requests += 1
                        site.first_no_content_request.set()
                    self.send_response(204)
                    self.send_header("Cache-Control", "no-store")
                    self.end_headers()
                    return
                request_num = 0
                if self.path == "/target":
                    with site._lock:
                        site.target_requests += 1
                        request_num = site.target_requests
                        site.first_target_request.set()
                should_stall = self.path == "/target" and (not site.stall_only_first or request_num == 1)
                stall = site.stall if should_stall else None
                if stall == "headers":
                    site.release.wait(STALL_LIMIT_S)
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                # Chrome may still bfcache a no-store page unless cookies change while it is
                # cached (CacheControlNoStoreCookieModified), so /other mutates a cookie to
                # ensure back() to /target fetches from the network.
                self.send_header("Cache-Control", "no-store")
                if self.path == "/other":
                    with site._lock:
                        site.other_requests += 1
                        cookie_val = site.other_requests
                    self.send_header("Set-Cookie", f"bfcache-evict={cookie_val}; Path=/")
                self.end_headers()
                if stall == "body":
                    # The document never finishes parsing, so DOMContentLoaded never fires.
                    self.wfile.write(b"<title>Stalled</title><body>first chunk")
                    self.wfile.flush()
                    site.release.wait(STALL_LIMIT_S)
                    return
                if self.path == "/link-to-no-content":
                    self.wfile.write(LINK_TO_NO_CONTENT_PAGE)
                    return
                self.wfile.write(PAGE)

            def log_message(self, *args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)

    def close(self) -> None:
        self.release.set()
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(timeout=3)


@pytest.fixture
def site() -> Iterator[StallingSite]:
    site = StallingSite()
    site.worker.start()
    yield site
    site.close()


@pytest.fixture
def runtime(tmp_path, site, monkeypatch) -> Iterator[SyncRuntime]:
    monkeypatch.setattr("surf_agent.backends.patchright.bridge.PAGE_LOAD_TIMEOUT_MS", PAGE_LOAD_TIMEOUT_MS)
    runtime = SyncRuntime(PatchrightRuntime(profile_dir=tmp_path / "profile", headless=True))
    yield runtime
    # A stalled load must not keep the browser from closing.
    site.release.set()
    runtime._run(asyncio.wait_for(runtime.stop_async(), timeout=10.0))


def assert_times_out_as_action_timeout(
    runtime: SyncRuntime, name: str, args: dict[str, object], *, extra_bound_s: float = 0.0
) -> BridgeCodedError:
    timeout_ms = int(args.get("timeoutMs") or PAGE_LOAD_TIMEOUT_MS)
    bound_s = timeout_ms / 1000 + extra_bound_s + SLACK_S
    with pytest.raises(BridgeCodedError) as raised:
        try:
            runtime._run(asyncio.wait_for(runtime.call_async(name, args), bound_s))
        except TimeoutError:
            pytest.fail(f"{name} was still waiting {bound_s:g}s after the call, past the {timeout_ms}ms page-load timeout")
    assert raised.value.code == ErrorCode.ACTION_TIMEOUT
    return raised.value


@live_only
@pytest.mark.parametrize("stall", ["headers", "body"])
def test_open_on_an_existing_thread_times_out_on_a_stalled_page(runtime, site, stall) -> None:
    runtime.call("open", {"thread": "main", "url": f"{site.url}/target"})
    site.stall = stall

    assert_times_out_as_action_timeout(runtime, "open", {"thread": "main", "url": f"{site.url}/target"})


@live_only
@pytest.mark.parametrize("stall", ["headers", "body"])
def test_open_on_a_thread_without_a_page_times_out_on_a_stalled_page(runtime, site, stall) -> None:
    site.stall = stall

    assert_times_out_as_action_timeout(runtime, "open", {"thread": "fresh", "url": f"{site.url}/target"})


@live_only
@pytest.mark.parametrize("stall", ["headers", "body"])
def test_back_times_out_on_a_stalled_page(runtime, site, stall) -> None:
    runtime.call("open", {"thread": "main", "url": f"{site.url}/target"})
    runtime.call("open", {"thread": "main", "url": f"{site.url}/other"})
    site.stall = stall

    assert_times_out_as_action_timeout(runtime, "back", {"thread": "main"})


def call_bounded(runtime: SyncRuntime, name: str, args: dict[str, object], timeout_s: float = FOLLOW_UP_TIMEOUT_S) -> str:
    try:
        return runtime._run(asyncio.wait_for(runtime.call_async(name, args), timeout_s))
    except TimeoutError:
        pytest.fail(f"{name} did not answer within {timeout_s:g}s")


@live_only
@pytest.mark.parametrize("case", ["open_fresh", "open_fresh_body", "open_existing", "back"])
def test_thread_recovers_after_stalled_page_load_times_out(runtime, site, case) -> None:
    if case == "open_fresh":
        thread = "fresh"
        expected_url = "about:blank"
        expected_title = ""
        expected_text = ""
        site.stall = "headers"
        assert_times_out_as_action_timeout(runtime, "open", {"thread": thread, "url": f"{site.url}/target"})
    elif case == "open_fresh_body":
        thread = "fresh"
        expected_url = f"{site.url}/target"
        expected_title = "Stalled"
        expected_text = "first chunk"
        site.stall = "body"
        assert_times_out_as_action_timeout(runtime, "open", {"thread": thread, "url": f"{site.url}/target"})
    elif case == "open_existing":
        thread = "main"
        expected_url = f"{site.url}/start"
        expected_title = "Page"
        expected_text = "Page body"
        runtime.call("open", {"thread": thread, "url": expected_url})
        site.stall = "headers"
        assert_times_out_as_action_timeout(runtime, "open", {"thread": thread, "url": f"{site.url}/target"})
    else:
        thread = "main"
        expected_url = f"{site.url}/other"
        expected_title = "Page"
        expected_text = "Page body"
        runtime.call("open", {"thread": thread, "url": f"{site.url}/target"})
        runtime.call("open", {"thread": thread, "url": expected_url})
        site.stall = "headers"
        assert_times_out_as_action_timeout(runtime, "back", {"thread": thread})

    assert json.loads(call_bounded(runtime, "eval", {"thread": thread, "code": "location.href"})) == expected_url
    assert json.loads(call_bounded(runtime, "eval", {"thread": thread, "code": "document.readyState"})) != "loading"
    assert call_bounded(runtime, "text", {"thread": thread}).strip() == expected_text

    state = json.loads(call_bounded(runtime, "state", {"thread": thread}))
    assert state["open"] is True
    assert state["url"] == expected_url
    assert state["title"] == expected_title

    listed = json.loads(call_bounded(runtime, "list", {}))
    entry = next((row for row in listed["pages"] if row["thread"] == thread), None)
    assert entry is not None
    assert entry["url"] == expected_url
    assert entry["title"] == expected_title


@live_only
def test_open_with_larger_timeout_loads_slow_page(runtime, site) -> None:
    site.stall = "headers"
    release_timer = threading.Timer(3.0, site.release.set)
    release_timer.start()
    try:
        call_bounded(
            runtime,
            "open",
            {"thread": "slow", "url": f"{site.url}/target", "timeoutMs": 8_000},
            timeout_s=8.0 + SLACK_S,
        )
    finally:
        release_timer.cancel()

    assert json.loads(call_bounded(runtime, "eval", {"thread": "slow", "code": "location.href"})) == f"{site.url}/target"
    assert call_bounded(runtime, "text", {"thread": "slow"}).strip() == "Page body"
    state = json.loads(call_bounded(runtime, "state", {"thread": "slow"}))
    assert state["url"] == f"{site.url}/target"
    assert state["title"] == "Page"


@live_only
def test_open_on_frozen_page_times_out_with_action_timeout(runtime, site) -> None:
    runtime.call("open", {"thread": "frozen", "url": f"{site.url}/start"})
    runtime.call("eval", {"thread": "frozen", "code": "() => void setTimeout(() => { while (true) {} }, 50)"})
    time.sleep(0.3)

    try:
        error = assert_times_out_as_action_timeout(
            runtime,
            "open",
            {"thread": "frozen", "url": f"{site.url}/other"},
            extra_bound_s=STOP_LOADING_TIMEOUT_S,
        )
        assert "may still be loading" in str(error).lower()
    finally:
        # The spinning renderer never answers a graceful close; closing the page drops the target.
        call_bounded(runtime, "close", {"thread": "frozen"}, timeout_s=5.0)


@live_only
def test_open_reopened_after_mid_load_close_shares_one_page_load_timeout(runtime, site) -> None:
    timeout_ms = 5_000
    close_after_s = timeout_ms / 2_000
    bound_s = timeout_ms / 1000 + SLACK_S
    # Keep a second window open so closing "main" does not tear down the whole browser context.
    runtime.call("open", {"thread": "keepalive", "url": f"{site.url}/start"})
    runtime.call("open", {"thread": "main", "url": f"{site.url}/start"})
    first_page = runtime.pages["main"].page
    site.stall = "body"

    closed = False

    async def close_mid_load() -> None:
        nonlocal closed
        while not site.first_target_request.is_set():
            await asyncio.sleep(0.02)
        await asyncio.sleep(close_after_s)
        await first_page.close()
        closed = True

    async def open_while_closing() -> None:
        closer = asyncio.create_task(close_mid_load())
        try:
            await asyncio.wait_for(
                runtime.call_async("open", {"thread": "main", "url": f"{site.url}/target", "timeoutMs": timeout_ms}),
                bound_s,
            )
        finally:
            closer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await closer

    with pytest.raises(BridgeCodedError) as raised:
        try:
            runtime._run(open_while_closing())
        except TimeoutError:
            pytest.fail(f"open was still waiting {bound_s:g}s after the call, past the {timeout_ms}ms page-load timeout")
    assert raised.value.code == ErrorCode.ACTION_TIMEOUT

    assert closed, "initial page was not closed mid-load"
    assert site.target_requests >= 2, "open did not retry in a new window after the page closed"

    state = json.loads(call_bounded(runtime, "state", {"thread": "main"}))
    assert state["open"] is True
    assert json.loads(call_bounded(runtime, "eval", {"thread": "main", "code": "document.readyState"})) != "loading"


@live_only
def test_open_reopens_when_page_closes_before_response_headers(runtime, site) -> None:
    target_url = f"{site.url}/target"
    timeout_ms = 5_000
    close_after_s = 1.0
    bound_s = timeout_ms / 1000 + SLACK_S
    # Keep a second window open so closing "main" does not tear down the whole browser context.
    runtime.call("open", {"thread": "keepalive", "url": f"{site.url}/start"})
    runtime.call("open", {"thread": "main", "url": f"{site.url}/start"})
    first_page = runtime.pages["main"].page
    site.stall = "headers"
    site.stall_only_first = True

    closed = False

    async def close_before_headers() -> None:
        nonlocal closed
        while not site.first_target_request.is_set():
            await asyncio.sleep(0.02)
        await asyncio.sleep(close_after_s)
        await first_page.close()
        closed = True

    async def open_while_closing() -> str:
        closer = asyncio.create_task(close_before_headers())
        try:
            return await asyncio.wait_for(
                runtime.call_async("open", {"thread": "main", "url": target_url, "timeoutMs": timeout_ms}),
                bound_s,
            )
        finally:
            closer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await closer

    try:
        result = runtime._run(open_while_closing())
    except TimeoutError:
        pytest.fail(f"open was still waiting {bound_s:g}s after the call, past the {timeout_ms}ms page-load timeout")

    assert result == f"opened {target_url}\n"
    assert closed, "initial page was not closed before response headers"
    assert site.target_requests == 2

    state = json.loads(call_bounded(runtime, "state", {"thread": "main"}))
    assert state["open"] is True
    assert state["url"] == target_url
    assert state["title"] == "Page"
    assert json.loads(call_bounded(runtime, "eval", {"thread": "main", "code": "location.href"})) == target_url
    assert call_bounded(runtime, "text", {"thread": "main"}).strip() == "Page body"


@live_only
def test_open_does_not_reopen_when_navigation_aborts_on_live_page(runtime, site) -> None:
    start_url = f"{site.url}/start"
    no_content_url = f"{site.url}/no-content"
    runtime.call("open", {"thread": "main", "url": start_url})
    before = json.loads(call_bounded(runtime, "state", {"thread": "main"}))

    with pytest.raises(Exception) as raised:
        call_bounded(
            runtime,
            "open",
            {"thread": "main", "url": no_content_url},
            timeout_s=PAGE_LOAD_TIMEOUT_MS / 1000 + SLACK_S,
        )

    assert getattr(raised.value, "code", None) != ErrorCode.PAGE_CLOSED
    assert getattr(raised.value, "code", None) != ErrorCode.ACTION_TIMEOUT
    assert site.no_content_requests == 1

    after = json.loads(call_bounded(runtime, "state", {"thread": "main"}))
    assert after["open"] is True
    assert after["page_id"] == before["page_id"]
    assert after["url"] == start_url
    assert json.loads(call_bounded(runtime, "eval", {"thread": "main", "code": "location.href"})) == start_url
    assert json.loads(call_bounded(runtime, "eval", {"thread": "main", "code": "document.title"})) == "Page"
    assert call_bounded(runtime, "text", {"thread": "main"}).strip() == "Page body"


@live_only
@pytest.mark.xfail(
    _patchright_older_than("1.65"),
    reason="issue #115: upstream Playwright 1.64 regression (microsoft/playwright#43279), fixed in 1.65",
    strict=True,
)
def test_click_on_no_content_link_returns_promptly_and_keeps_page_title(runtime, site) -> None:
    page_url = f"{site.url}/link-to-no-content"
    runtime.call("open", {"thread": "main", "url": page_url})

    result = call_bounded(
        runtime,
        "click",
        {"thread": "main", "uid": "#no-content"},
        timeout_s=FOLLOW_UP_TIMEOUT_S,
    )
    assert result.strip() == "clicked"
    assert site.first_no_content_request.wait(timeout=FOLLOW_UP_TIMEOUT_S), (
        f"/no-content was not requested within {FOLLOW_UP_TIMEOUT_S:g}s"
    )
    assert site.no_content_requests == 1

    expected_title = json.loads(call_bounded(runtime, "eval", {"thread": "main", "code": "document.title"}))
    assert expected_title == "Page"
    assert json.loads(call_bounded(runtime, "eval", {"thread": "main", "code": "location.href"})) == page_url

    state = json.loads(call_bounded(runtime, "state", {"thread": "main"}))
    assert state["open"] is True
    assert state["url"] == page_url
    assert state["title"] == expected_title

    listed = json.loads(call_bounded(runtime, "list", {}))
    entry = next((row for row in listed["pages"] if row["thread"] == "main"), None)
    assert entry is not None
    assert entry["url"] == page_url
    assert entry["title"] == expected_title


def test_open_does_not_reload_when_page_load_timeout_is_exhausted_before_reopen(tmp_path) -> None:
    start_url = "https://site.test/start"
    target_url = "https://site.test/target"
    timeout_ms = 200
    # Longer than timeout_ms so the replacement Chrome window finishes opening only after the budget ran out.
    reopen_delay_s = 0.35

    class FakePage:
        def __init__(self, context: FakeContext, url: str, target_id: str) -> None:
            self.context = context
            self.url = url
            self.target_id = target_id
            self.closed = False
            self.close_on_goto = False

        def on(self, event: str, handler: object) -> None:
            pass

        def is_closed(self) -> bool:
            return self.closed

        def close(self) -> None:
            self.closed = True

        async def goto(self, url: str, wait_until: str | None = None, timeout: int | None = None) -> None:
            self.context.goto_urls.append(url)
            if self.close_on_goto:
                self.closed = True
                raise RuntimeError("Target page, context or browser has been closed")
            # Yield like a real navigation so an expired asyncio.timeout still cancels it,
            # proving the failure without the early-exit guard is the unwanted second load.
            await asyncio.sleep(0)
            self.url = url

    class FakeSession:
        def __init__(self, context: FakeContext, page: FakePage | None) -> None:
            self.context = context
            self.page = page

        def on(self, event: str, handler: object) -> None:
            pass

        async def send(self, method: str, params: dict[str, object] | None = None) -> dict[str, object]:
            if method in {"Target.setDiscoverTargets", "Page.resetNavigationHistory", "Page.stopLoading"}:
                return {}
            if method == "Target.getTargetInfo":
                assert self.page is not None
                return {"targetInfo": {"targetId": self.page.target_id}}
            if method == "Target.getTargets":
                return {
                    "targetInfos": [
                        {"targetId": p.target_id, "type": "page"}
                        for p in self.context.pages
                        if not p.is_closed()
                    ]
                }
            if method == "Target.closeTarget":
                assert params is not None
                for p in self.context.pages:
                    if p.target_id == params["targetId"]:
                        p.close()
                return {"success": True}
            if method == "Target.createTarget":
                if self.context.create_target_delay_s:
                    await asyncio.sleep(self.context.create_target_delay_s)
                target_id = f"target-{len(self.context.created_targets) + 1}"
                self.context.created_targets.append(target_id)
                url = str((params or {}).get("url") or "about:blank")
                self.context.pages.append(FakePage(self.context, url, target_id))
                return {"targetId": target_id}
            raise AssertionError(f"unexpected CDP method: {method}")

        def detach(self) -> None:
            pass

    class FakeContext:
        def __init__(self) -> None:
            self.pages: list[FakePage] = []
            self.goto_urls: list[str] = []
            self.created_targets: list[str] = []
            self.create_target_delay_s = 0.0
            self.browser = types.SimpleNamespace(
                new_browser_cdp_session=lambda: FakeSession(self, None)
            )

        def new_page(self) -> FakePage:
            raise AssertionError("open() should create a background window via CDP, not new_page()")

        def new_cdp_session(self, page: FakePage) -> FakeSession:
            return FakeSession(self, page)

    context = FakeContext()
    runtime = SyncRuntime(PatchrightRuntime(profile_dir=tmp_path / "profile"))
    runtime.browser_or_context = context

    runtime.call("open", {"thread": "main", "url": start_url})
    first_page = context.pages[0]
    first_page.close_on_goto = True
    context.create_target_delay_s = reopen_delay_s

    with pytest.raises(BridgeCodedError) as raised:
        runtime._run(
            runtime.call_async("open", {"thread": "main", "url": target_url, "timeoutMs": timeout_ms})
        )

    assert raised.value.code == ErrorCode.ACTION_TIMEOUT
    assert len(context.created_targets) == 2, "open did not enter the reopen path after the page closed"
    assert [u for u in context.goto_urls if u == target_url] == [target_url], (
        "open started a second load even though no page-load timeout remained"
    )
