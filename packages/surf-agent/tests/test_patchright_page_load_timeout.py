"""open() and back() onto a page that stalls end in a classified action_timeout (issue #103)."""
from __future__ import annotations

import asyncio
import os
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from runtime_driver import SyncRuntime
from surf_agent.backends.bridge_common import BridgeCodedError
from surf_agent.backends.patchright.bridge import PatchrightRuntime
from surf_agent.errors import ErrorCode

PAGE_LOAD_TIMEOUT_MS = 2_000
# Past the page-load timeout, for the bridge's own bookkeeping around it.
SLACK_S = 1.5
# The server holds a stalled response for this long at most; teardown releases it sooner.
STALL_LIMIT_S = 30.0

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
        site = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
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
    runtime.stop()


def assert_times_out_as_action_timeout(runtime: SyncRuntime, name: str, args: dict[str, object]) -> None:
    bound_s = PAGE_LOAD_TIMEOUT_MS / 1000 + SLACK_S
    with pytest.raises(BridgeCodedError) as raised:
        try:
            runtime._run(asyncio.wait_for(runtime.call_async(name, args), bound_s))
        except TimeoutError:
            pytest.fail(f"{name} was still waiting {bound_s:g}s after the call, past the {PAGE_LOAD_TIMEOUT_MS}ms page-load timeout")
    assert raised.value.code == ErrorCode.ACTION_TIMEOUT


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
