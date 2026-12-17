"""open() and back() onto a page that stalls end in action_timeout and leave the thread usable (issues #103, #109, #110)."""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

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

live_only = pytest.mark.skipif(
    os.environ.get("SURF_TEST_LIVE_PATCHRIGHT") != "1",
    reason="requires installed Chrome and Patchright; set SURF_TEST_LIVE_PATCHRIGHT=1",
)


class StallingSite:
    """A local site whose /target page stalls on demand: before its headers or after its first chunk."""

    def __init__(self) -> None:
        self.stall: str | None = None
        self.release = threading.Event()
        self.target_requests = 0
        self.first_target_request = threading.Event()
        self._lock = threading.Lock()
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                if self.path == "/target":
                    with site._lock:
                        site.target_requests += 1
                        site.first_target_request.set()
                stall = site.stall if self.path == "/target" else None
                if stall == "headers":
                    site.release.wait(STALL_LIMIT_S)
                self.send_response(200)
                self.send_header("Content-Type", "text/html")
                # Not bfcache-eligible, so back() fetches the page again.
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                if stall == "body":
                    # The document never finishes parsing, so DOMContentLoaded never fires.
                    self.wfile.write(b"<title>Stalled</title><body>first chunk")
                    self.wfile.flush()
                    site.release.wait(STALL_LIMIT_S)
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
        pytest.fail(f"{name} did not answer within {timeout_s:g}s after a timed-out load")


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
    # Keep a second window open so closing "main" does not tear down the whole browser context.
    runtime.call("open", {"thread": "keepalive", "url": f"{site.url}/start"})
    runtime.call("open", {"thread": "main", "url": f"{site.url}/start"})
    first_page = runtime.pages["main"].page
    loop = runtime._runner.get_loop()
    site.stall = "body"

    closed = threading.Event()
    cancel_close = threading.Event()

    def close_mid_load() -> None:
        if not site.first_target_request.wait(timeout=timeout_ms / 1000):
            return
        if cancel_close.wait(timeout=close_after_s):
            return
        future = asyncio.run_coroutine_threadsafe(first_page.close(), loop)
        future.result(timeout=5.0)
        closed.set()

    closer = threading.Thread(target=close_mid_load, daemon=True)
    closer.start()
    try:
        assert_times_out_as_action_timeout(
            runtime,
            "open",
            {"thread": "main", "url": f"{site.url}/target", "timeoutMs": timeout_ms},
        )
    finally:
        cancel_close.set()
        closer.join(timeout=5.0)

    assert closed.is_set(), "initial page was not closed mid-load"
    assert site.target_requests >= 2, "open did not retry in a new window after the page closed"
