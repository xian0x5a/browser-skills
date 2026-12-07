from __future__ import annotations

import json
import traceback
import urllib.error
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from surf_agent.backends.bridge_common import PageSlot
from surf_agent.backends.local_bridge import LocalBridgeClient
from surf_agent.backends.patchright.backend import PatchrightBackend, PatchrightBridgeClient
from runtime_driver import SyncRuntime
from surf_agent.backends.patchright.bridge import PatchrightRuntime
from surf_agent.backends.patchright.constants import CONTEXT_RESTART_REQUIRED
from surf_agent.runtime import SurfAgent
from surf_agent import Browser
from surf_agent.errors import BridgeIdentityUnproven, BridgeToolError, BridgeUnavailable, SurfAgentError


class Page:
    def __init__(self, events: list[str], name: str, *, close_error: Exception | None = None) -> None:
        self.events = events
        self.name = name
        self.close_error = close_error
        self.closed = False

    def close(self) -> None:
        self.events.append(self.name)
        if self.close_error is not None:
            raise self.close_error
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
        self.browser = SimpleNamespace(new_browser_cdp_session=NoTabsSession)

    def new_page(self):
        raise AssertionError("closing a thread must not open a page")


class BridgeClient:
    def __init__(self, result: dict[str, object] | None) -> None:
        self.result = result
        self.calls: list[tuple[str, dict[str, object]]] = []

    def call_tool_if_running(self, name: str, args: dict[str, object] | None = None) -> str | None:
        self.calls.append((name, args or {}))
        if self.result is None:
            return None
        return json.dumps(self.result, sort_keys=True) + "\n"


def local_client(tmp_path: Path) -> LocalBridgeClient:
    return LocalBridgeClient(
        backend_label="Test",
        module_name="test.bridge",
        timeout_s=1.0,
        port=9555,
        profile_dir=tmp_path / "profile",
    )


def bridge_response(result: str) -> MagicMock:
    response = MagicMock()
    response.read.return_value = json.dumps({"result": result}).encode()
    response.__enter__.return_value = response
    return response


def health_response(payload: dict[str, object]) -> MagicMock:
    response = MagicMock()
    response.status = 200
    response.read.return_value = json.dumps(payload).encode()
    response.__enter__.return_value = response
    return response


def runtime_with_pages(tmp_path: Path, pages: dict[str, tuple[Page, int]]) -> PatchrightRuntime:
    runtime = SyncRuntime(PatchrightRuntime(profile_dir=tmp_path / "profile"))
    runtime.pages = {
        thread: PageSlot(page=page, page_id=page_id, target_id=f"target-{page_id}")
        for thread, (page, page_id) in pages.items()
    }
    runtime.browser_or_context = Context([page for page, _page_id in pages.values()])
    return runtime


def test_call_tool_if_running_returns_none_when_initially_unhealthy(tmp_path: Path) -> None:
    client = local_client(tmp_path)
    dispatched: list[bool] = []

    with (
        patch.object(client, "_health_ok", return_value=False),
        patch.object(client, "_ensure_running") as ensure_running,
        patch("surf_agent.backends.local_bridge.urllib.request.urlopen") as urlopen,
    ):
        assert (
            client.call_tool_if_running(
                "close-matching",
                {"pattern": "*"},
                on_request_may_have_been_dispatched=lambda: dispatched.append(True),
            )
            is None
        )

    assert dispatched == []
    ensure_running.assert_not_called()
    urlopen.assert_not_called()


def test_call_tool_if_running_returns_none_when_bridge_disappears_without_starting(tmp_path: Path) -> None:
    client = local_client(tmp_path)
    dispatched: list[bool] = []

    with (
        patch.object(client, "_health_ok", return_value=True),
        patch.object(client, "_ensure_running") as ensure_running,
        patch("surf_agent.backends.local_bridge.subprocess.Popen") as popen,
        patch(
            "surf_agent.backends.local_bridge.urllib.request.urlopen",
            side_effect=urllib.error.URLError(ConnectionRefusedError("connection refused")),
        ),
    ):
        assert (
            client.call_tool_if_running(
                "close-matching",
                {"pattern": "*"},
                on_request_may_have_been_dispatched=lambda: dispatched.append(True),
            )
            is None
        )

    assert dispatched == [True]
    ensure_running.assert_not_called()
    popen.assert_not_called()


def test_call_tool_if_running_returns_healthy_bridge_result(tmp_path: Path) -> None:
    client = local_client(tmp_path)

    with (
        patch.object(client, "_health_ok", return_value=True),
        patch("surf_agent.backends.local_bridge.urllib.request.urlopen", return_value=bridge_response("closed\n")),
    ):
        assert client.call_tool_if_running("close-matching", {"pattern": "*"}) == "closed\n"


def test_call_tool_if_running_treats_a_stopping_bridge_as_not_running(tmp_path: Path) -> None:
    client = PatchrightBridgeClient(timeout_s=1, port=9555, profile_dir=tmp_path / "profile")
    restart_required = urllib.error.HTTPError(
        "http://127.0.0.1:9555/call",
        500,
        "Internal Server Error",
        hdrs=None,
        fp=BytesIO(json.dumps({"error": CONTEXT_RESTART_REQUIRED, "code": None}).encode()),
    )

    with (
        # Healthy for the preflight and the first wait poll, then gone: the stop finished.
        patch.object(client, "_health_ok", side_effect=[True, True, False]),
        patch("surf_agent.backends.local_bridge.BRIDGE_HEALTH_POLL_INTERVAL_S", 0),
        patch("surf_agent.backends.local_bridge.urllib.request.urlopen", side_effect=restart_required),
    ):
        assert client.call_tool_if_running("state", {"thread": "main"}) is None


def test_call_tool_if_running_preserves_bridge_errors(tmp_path: Path) -> None:
    client = local_client(tmp_path)
    http_error = urllib.error.HTTPError(
        "http://127.0.0.1:9555/call",
        500,
        "Internal Server Error",
        hdrs=None,
        fp=BytesIO(b'{"error":"bridge failed"}'),
    )

    with (
        patch.object(client, "_health_ok", return_value=True),
        patch("surf_agent.backends.local_bridge.urllib.request.urlopen", side_effect=http_error),
        pytest.raises(SurfAgentError, match="Test bridge tool close-matching failed: bridge failed"),
    ):
        client.call_tool_if_running("close-matching", {"pattern": "*"})

    with (
        patch.object(client, "_health_ok", return_value=True),
        patch(
            "surf_agent.backends.local_bridge.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ),
        pytest.raises(
            BridgeUnavailable,
            match="Test bridge tool close-matching timed out after 1s",
        ),
    ):
        client.call_tool_if_running("close-matching", {"pattern": "*"})



def test_bridge_tool_error_traceback_omits_the_http_transport(tmp_path: Path) -> None:
    # The HTTP 500 only carries the bridge's structured error; chaining it buried the message.
    client = local_client(tmp_path)
    http_error = urllib.error.HTTPError(
        "http://127.0.0.1:9555/call", 500, "Internal Server Error", hdrs=None, fp=BytesIO(b'{"error":"bridge failed"}')
    )

    with (
        patch.object(client, "_health_ok", return_value=True),
        patch("surf_agent.backends.local_bridge.urllib.request.urlopen", side_effect=http_error),
        pytest.raises(SurfAgentError) as raised,
    ):
        client.call_tool_if_running("close-matching", {"pattern": "*"})

    rendered = "".join(traceback.format_exception(raised.value))
    assert "HTTPError" not in rendered
    assert "bridge failed" in rendered

def test_bridge_error_reply_carries_page_events_apart_from_the_detail(tmp_path: Path) -> None:
    client = local_client(tmp_path)
    reply = {"error": "wait timed out", "code": "wait_timeout", "page_events": "x\n"}
    http_error = urllib.error.HTTPError(
        "http://127.0.0.1:9555/call", 500, "Internal Server Error", hdrs=None, fp=BytesIO(json.dumps(reply).encode())
    )

    with (
        patch.object(client, "_health_ok", return_value=True),
        patch("surf_agent.backends.local_bridge.urllib.request.urlopen", side_effect=http_error),
        pytest.raises(BridgeToolError) as raised,
    ):
        client.call_tool_if_running("wait-for", {"thread": "main"})

    assert raised.value.page_events == "x\n"
    assert raised.value.detail == "wait timed out"


def test_patchright_health_proves_the_configured_profile_identity(
    tmp_path: Path,
) -> None:
    profile_dir = tmp_path / "profile"
    client = PatchrightBridgeClient(
        timeout_s=1,
        port=9555,
        profile_dir=profile_dir,
    )
    runtime = SyncRuntime(PatchrightRuntime(profile_dir=profile_dir))

    with patch(
        "surf_agent.backends.local_bridge.urllib.request.urlopen",
        side_effect=[
            health_response(runtime.health_payload()),
            bridge_response("inspected\n"),
        ],
    ):
        assert client.call_tool_if_running("state", {}) == "inspected\n"


def test_patchright_health_rejects_a_mismatched_bridge_identity(
    tmp_path: Path,
) -> None:
    client = PatchrightBridgeClient(
        timeout_s=1,
        port=9555,
        profile_dir=tmp_path / "profile",
    )

    with (
        patch(
            "surf_agent.backends.local_bridge.urllib.request.urlopen",
            return_value=health_response(
                {
                    "status": "ok",
                    "backend": "patchright",
                    "profile_identity": "different-profile",
                }
            ),
        ),
        pytest.raises(BridgeIdentityUnproven),
    ):
        client.call_tool_if_running("state", {})


def test_close_matching_closes_matching_managed_threads_in_sorted_order(tmp_path: Path) -> None:
    events: list[str] = []
    runtime = runtime_with_pages(
        tmp_path,
        {
            "agent-z": (Page(events, "agent-z"), 30),
            "other": (Page(events, "other"), 40),
            "agent-a": (Page(events, "agent-a"), 10),
        },
    )

    unowned = Page(events, "unowned")
    runtime.browser_or_context = Context([slot.page for slot in runtime.pages.values()] + [unowned])

    result = json.loads(runtime.call("close-matching", {"pattern": " agent-* "}))

    assert result == {
        "closed": [
            {"page_id": 10, "thread": "agent-a"},
            {"page_id": 30, "thread": "agent-z"},
        ],
        "failed": [],
        "pattern": "agent-*",
    }
    assert events == ["agent-a", "agent-z"]
    assert unowned.closed is False
    assert set(runtime.pages) == {"other"}


def test_close_matching_keeps_failed_slot_and_continues_with_later_threads(tmp_path: Path) -> None:
    events: list[str] = []
    runtime = runtime_with_pages(
        tmp_path,
        {
            "agent-a": (Page(events, "agent-a", close_error=RuntimeError("cannot close")), 10),
            "agent-b": (Page(events, "agent-b"), 20),
            "other": (Page(events, "other"), 30),
        },
    )

    result = json.loads(runtime.call("close-matching", {"pattern": "agent-*"}))

    assert result == {
        "closed": [{"page_id": 20, "thread": "agent-b"}],
        "failed": [{"page_id": 10, "thread": "agent-a"}],
        "pattern": "agent-*",
    }
    assert events == ["agent-a", "agent-b"]
    assert set(runtime.pages) == {"agent-a", "other"}


def test_close_all_requests_shutdown_after_response(tmp_path: Path) -> None:
    events: list[str] = []
    page = Page(events, "agent-a")
    context = Context([page])
    runtime = runtime_with_pages(tmp_path, {"agent-a": (page, 10)})
    runtime.browser_or_context = context

    assert json.loads(runtime.call("close-matching", {"pattern": "*"})) == {
        "closed": [{"page_id": 10, "thread": "agent-a"}],
        "failed": [],
        "pattern": "*",
    }
    assert runtime.shutdown_requested is False

    runtime.after_response("close-matching")
    assert runtime.shutdown_requested is True
    assert runtime.finish_response("close-matching") is True
    assert runtime.browser_or_context is None


def test_close_all_keeps_bridge_running_when_visible_page_remains(tmp_path: Path) -> None:
    events: list[str] = []
    page = Page(events, "agent-a")
    context = Context([page])
    runtime = runtime_with_pages(tmp_path, {"agent-a": (page, 10)})
    runtime.browser_or_context = context

    runtime.call("close-matching", {"pattern": "*"})
    context.pages.append(Page(events, "new-visible"))
    runtime.after_response("close-matching")

    assert runtime.finish_response("close-matching") is False
    assert runtime.shutdown_requested is False
    assert runtime.browser_or_context is context


@pytest.mark.parametrize(
    ("result", "expected_exit"),
    [
        ({"pattern": "agent-*", "closed": [{"thread": "agent-a", "page_id": 1}], "failed": []}, 0),
        ({"pattern": "agent-*", "closed": [], "failed": [{"thread": "agent-a", "page_id": 1}]}, 1),
    ],
)
def test_patchright_backend_routes_close_matching_and_maps_failures(
    capsys: pytest.CaptureFixture[str], result: dict[str, object], expected_exit: int
) -> None:
    client = BridgeClient(result)
    backend = PatchrightBackend(SimpleNamespace(patchright_client=client), client=client, welcome_url=lambda: "about:blank")

    assert backend.close_matching(" agent-* ") == expected_exit
    assert client.calls == [("close-matching", {"pattern": "agent-*"})]
    assert capsys.readouterr().out == ""


def test_patchright_backend_returns_empty_result_when_nonstarting_call_is_unavailable(capsys: pytest.CaptureFixture[str]) -> None:
    client = BridgeClient(None)
    backend = PatchrightBackend(SimpleNamespace(patchright_client=client), client=client, welcome_url=lambda: "about:blank")

    assert backend.close_matching(" agent-* ") == 0
    assert client.calls == [("close-matching", {"pattern": "agent-*"})]
    assert capsys.readouterr().out == ""


def test_patchright_backend_rejects_empty_close_matching_pattern() -> None:
    client = BridgeClient(None)
    backend = PatchrightBackend(SimpleNamespace(patchright_client=client), client=client, welcome_url=lambda: "about:blank")

    with pytest.raises(SurfAgentError, match="close-matching requires a thread glob pattern") as error:
        backend.close_matching("  ")

    assert error.value.exit_code == 2
    assert client.calls == []


def test_browser_close_all_reaches_patchright_close_matching(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    client = BridgeClient({"pattern": "*", "closed": [], "failed": []})
    with patch.dict("os.environ", {"SURF_AGENT_HOME": str(tmp_path)}, clear=True):
        agent = SurfAgent(thread="thread")
        agent.patchright_client = client
        with patch("surf_agent.browser.SurfAgent", return_value=agent):
            Browser().close_matching("*")

    assert client.calls == [("close-matching", {"pattern": "*"})]
    assert capsys.readouterr().out == ""


def patchright_backend_over(client: LocalBridgeClient) -> PatchrightBackend:
    agent = SimpleNamespace(patchright_client=client, thread="agent-1")
    return PatchrightBackend(agent, client=client, welcome_url=lambda: "about:blank")


def test_close_without_a_running_bridge_succeeds_without_starting_one(tmp_path: Path) -> None:
    client = local_client(tmp_path)

    with (
        patch.object(client, "_health_ok", return_value=False),
        patch.object(client, "_ensure_running", side_effect=AssertionError("close started a bridge")),
        patch("surf_agent.backends.local_bridge.urllib.request.urlopen") as urlopen,
    ):
        assert patchright_backend_over(client).close() == 0

    urlopen.assert_not_called()


def test_close_with_a_running_bridge_sends_the_close_call(tmp_path: Path) -> None:
    client = local_client(tmp_path)

    with (
        patch.object(client, "_health_ok", return_value=True),
        patch.object(client, "_ensure_running"),
        patch("surf_agent.backends.local_bridge.urllib.request.urlopen", return_value=bridge_response("closed\n")) as urlopen,
    ):
        assert patchright_backend_over(client).close() == 0

    assert urlopen.call_count == 1
    assert json.loads(urlopen.call_args.args[0].data)["name"] == "close"


def listed_threads(runtime: PatchrightRuntime) -> list[str]:
    return [row["thread"] for row in json.loads(runtime.call("list", {}))["pages"]]


def test_failed_close_keeps_the_thread_listed_until_a_later_close_succeeds(tmp_path: Path) -> None:
    events: list[str] = []
    page = Page(events, "main", close_error=RuntimeError("cannot close"))
    runtime = runtime_with_pages(tmp_path, {"main": (page, 10)})

    with pytest.raises(RuntimeError, match="cannot close"):
        runtime.call("close", {"thread": "main"})
    assert listed_threads(runtime) == ["main"]

    page.close_error = None
    assert runtime.call("close", {"thread": "main"}) == "closed\n"
    assert page.closed is True
    assert listed_threads(runtime) == []


def test_new_keeps_the_old_thread_listed_when_closing_its_pages_fails(tmp_path: Path) -> None:
    events: list[str] = []
    page = Page(events, "main", close_error=RuntimeError("cannot close"))
    runtime = runtime_with_pages(tmp_path, {"main": (page, 10)})

    with pytest.raises(RuntimeError, match="cannot close"):
        runtime.call("new", {"thread": "main"})
    assert listed_threads(runtime) == ["main"]

    page.close_error = None
    assert runtime.call("close", {"thread": "main"}) == "closed\n"
    assert page.closed is True
    assert listed_threads(runtime) == []


def test_bridge_startup_failure_shows_how_to_run_the_bridge_in_the_foreground(tmp_path: Path) -> None:
    client = PatchrightBridgeClient(timeout_s=1, port=9555, profile_dir=tmp_path / "profile")

    with (
        patch.object(client, "_health_ok", return_value=False),
        patch("surf_agent.backends.local_bridge.subprocess.Popen"),
        # A deadline already past: the wait loop never runs.
        patch("surf_agent.backends.local_bridge.CHROME_NEW_WINDOW_TIMEOUT_S", -1.0),
        patch("surf_agent.backends.local_bridge.time.sleep"),
        pytest.raises(SurfAgentError, match="did not become healthy") as raised,
    ):
        client._ensure_running()

    message = str(raised.value)
    assert "-m surf_agent.backends.patchright.bridge" in message
    assert "--port 9555" in message
    # Health never depends on Chrome, so a missing Chrome cannot be why startup failed.
    assert "Google Chrome" not in message
