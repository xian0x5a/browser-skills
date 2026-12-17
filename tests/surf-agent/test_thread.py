from __future__ import annotations

from dataclasses import dataclass
import io
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from surf_agent.backends.local_bridge import LocalBridgeBackend
from surf_agent.snapshots import SnapshotCapture
from surf_agent.errors import BridgeToolError, SurfAgentError
from surf_agent.thread import Thread


@dataclass
class FakeBackend:
    snapshots: list[SnapshotCapture]
    opened: list[str]
    close_status: int = 0
    closed: int = 0
    capture_calls: int = 0

    def open(self, url: str, timeout_ms: int | None = None) -> str:
        self.opened.append(url)
        return f"opened {url}"

    def capture_snapshot(self) -> SnapshotCapture:
        self.capture_calls += 1
        return self.snapshots.pop(0)

    def close(self) -> int:
        self.closed += 1
        return self.close_status

@dataclass
class FakeAgent:
    browser_backend: FakeBackend


def capture(text: str, *, page_id: int = 1) -> SnapshotCapture:
    return SnapshotCapture(
        text=text,
        page_id=page_id,
        url="https://example.test/",
        title="Example",
        origin="https://example.test",
        url_without_fragment="https://example.test/",
    )


def observation_frames(output: str) -> list[tuple[int, str]]:
    matches = re.findall(
        r"--- BEGIN observation (\d+) ---\n(.*?)--- END observation \1 ---\n",
        output,
        flags=re.S,
    )
    assert matches, output
    return [(int(number), body) for number, body in matches]


def use_backend(monkeypatch: pytest.MonkeyPatch, backend: FakeBackend) -> None:
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: FakeAgent(backend))


def test_thread_constructs_named_context_and_open_delegates(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = FakeBackend([], [])
    created: list[str] = []

    def create_agent(name: str) -> FakeAgent:
        created.append(name)
        return FakeAgent(backend)

    monkeypatch.setattr("surf_agent.thread._create_agent", create_agent)

    thread = Thread("research")

    assert created == ["research"]
    assert thread.open("https://example.test") == "opened https://example.test"
    assert backend.opened == ["https://example.test"]


def test_snapshot_is_complete_typed_value_and_does_not_advance_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    first = capture("first\n")
    second = capture("second\n")
    backend = FakeBackend([first, second], [])
    use_backend(monkeypatch, backend)
    thread = Thread("research")

    thread.snapshot()  # silent observation must not become an emission baseline
    observed = thread.snapshot()
    output = io.StringIO()
    thread.emit(observed, sink=output)

    assert observed.text == second.text
    assert observation_frames(output.getvalue())[0][1] == second.text
    assert backend.capture_calls == 2


def test_last_emitted_snapshot_is_baseline_not_last_silent_capture(monkeypatch: pytest.MonkeyPatch) -> None:
    emitted = capture("".join(f"stable line {index}\n" for index in range(220)))
    silent = capture(emitted.text.replace("stable line 100", "silent change"))
    next_emitted = capture(emitted.text.replace("stable line 101", "emitted change"))
    backend = FakeBackend([silent, next_emitted], [])
    use_backend(monkeypatch, backend)
    thread = Thread("research")
    first_output = io.StringIO()

    thread.emit(emitted, sink=first_output)
    thread.snapshot()
    second_output = io.StringIO()
    thread.emit(next_emitted, sink=second_output)

    assert "+emitted change" in second_output.getvalue()
    assert "silent change" not in second_output.getvalue()


def test_emit_does_not_capture_and_explicit_full_establishes_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    first = capture("".join(f"stable line {index}\n" for index in range(220)))
    second = capture(first.text.replace("stable line 100", "changed line 100"))
    backend = FakeBackend([], [])
    use_backend(monkeypatch, backend)
    thread = Thread("research")

    output = io.StringIO()
    thread.emit(first, full=True, sink=output)
    thread.emit(second, sink=output)

    assert backend.capture_calls == 0
    assert observation_frames(output.getvalue())[0][1] == first.text
    assert "+changed line 100" in output.getvalue()


def test_output_failure_does_not_advance_baseline(monkeypatch: pytest.MonkeyPatch) -> None:
    first = capture("".join(f"stable line {index}\n" for index in range(220)))
    second = capture(first.text.replace("stable line 100", "changed line 100"))
    third = capture(first.text.replace("stable line 101", "third change"))
    backend = FakeBackend([], [])
    use_backend(monkeypatch, backend)
    thread = Thread("research")
    thread.emit(first, sink=io.StringIO())

    class FailingSink:
        def write(self, _value: str) -> int:
            raise OSError("closed output")

    with pytest.raises(OSError):
        thread.emit(second, sink=FailingSink())
    output = io.StringIO()
    thread.emit(third, sink=output)

    assert "+third change" in output.getvalue()
    assert "changed line 100" not in output.getvalue()


def test_navigation_clears_emission_baseline_and_handles_are_independent(monkeypatch: pytest.MonkeyPatch) -> None:
    first = capture("".join(f"stable line {index}\n" for index in range(220)))
    second = capture(first.text.replace("stable line 1", "new page line 1"), page_id=2)
    first_backend = FakeBackend([], [])
    second_backend = FakeBackend([], [])
    backends = {"first": first_backend, "second": second_backend}
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda name: FakeAgent(backends[name]))
    first_thread = Thread("first")
    second_thread = Thread("second")
    first_thread.emit(first, sink=io.StringIO())

    first_thread.open("https://example.test/new")
    output = io.StringIO()
    first_thread.emit(second, sink=output)
    independent = io.StringIO()
    second_thread.emit(second, sink=independent)

    assert observation_frames(output.getvalue())[0][1] == second.text
    assert observation_frames(independent.getvalue())[0][1] == second.text


def test_rebuilt_handle_for_the_same_thread_continues_its_diffs(monkeypatch: pytest.MonkeyPatch) -> None:
    # Agents rebuild Thread(name) in every session cell; the diff chain must survive that.
    use_backend(monkeypatch, FakeBackend([], []))
    before = capture("".join(f"stable line {index}\n" for index in range(220)))
    changed = capture(before.text.replace("stable line 100", "changed line"))
    first_output, rebuilt_output = io.StringIO(), io.StringIO()

    Thread("research").emit(before, sink=first_output)
    Thread("research").emit(changed, sink=rebuilt_output)

    before_id, _ = observation_frames(first_output.getvalue())[0]
    changed_id, body = observation_frames(rebuilt_output.getvalue())[0]
    assert body.startswith(f"--- observation {before_id}\n+++ observation {changed_id}\n")
    assert "+changed line\n" in body


def test_close_raises_on_backend_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = FakeBackend([], [], close_status=1)
    use_backend(monkeypatch, backend)
    thread = Thread("research")

    with pytest.raises(SurfAgentError, match="close"):
        thread.close()
    assert backend.closed == 1


def test_close_is_silent_through_real_local_backend(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    class StubClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []

        # A running bridge: close reaches it without starting one.
        def call_tool_if_running(self, name: str, args: dict[str, object]) -> str:
            self.calls.append((name, args))
            return "closed by bridge\n"

    class Agent:
        thread = "research"

    client = StubClient()
    agent = Agent()
    agent.stub_client = client
    backend = LocalBridgeBackend(agent, client=client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    backend.display_name = "Stub"
    agent.browser_backend = backend
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: agent)

    Thread("research").close()

    assert client.calls == [("close", {"thread": "research"})]
    assert capsys.readouterr().out == ""

    backend.close()
    assert capsys.readouterr().out == ""


def test_thread_rejects_unsafe_names(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SurfAgentError):
        Thread("../shared")


def test_actions_use_real_local_backend_without_stdout(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    class StubClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []

        def call_tool(self, name: str, args: dict[str, object], **_transport: object) -> str:
            self.calls.append((name, args))
            if name == "eval":
                return json.dumps({"ready": True}) + "\n"
            return f"{name} ok\n"

        def call_tool_if_running(self, name: str, args: dict[str, object]) -> str | None:
            self.calls.append((name, args))
            if name == "state":
                return json.dumps({"open": True})
            return None

    class Agent:
        thread = "research"

    client = StubClient()
    agent = Agent()
    agent.stub_client = client
    backend = LocalBridgeBackend(agent, client=client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    backend.display_name = "Stub"
    agent.browser_backend = backend
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: agent)
    thread = Thread("research")

    assert thread.is_open() is True
    assert thread.click("@button") == "click ok\n"
    assert thread.fill("@name", "Ada Lovelace") == "fill ok\n"
    resume = tmp_path / "resume.pdf"
    resume.write_bytes(b"%PDF")
    assert thread.upload("input[type=file]", resume) == "upload ok\n"
    assert thread.type_text("hello") == "type ok\n"
    assert thread.press("Enter") == "press ok\n"
    assert thread.scroll("down") == "scroll ok\n"
    assert thread.sleep(250) == "sleep ok\n"
    assert thread.wait("Loaded") == "wait-for ok\n"
    assert thread.back() == "back ok\n"
    assert thread.text() == "text ok\n"
    assert thread.screenshot(str(tmp_path / "shot.png"), full_page=True) == "screenshot ok\n"
    assert thread.evaluate("({ready: true})") == {"ready": True}

    assert [name for name, _args in client.calls] == [
        "state", "click", "fill", "upload", "type", "press", "scroll", "sleep", "wait-for", "back", "text", "screenshot", "eval"
    ]
    assert client.calls[3][1]["paths"] == [str(resume)]
    assert client.calls[7][1]["milliseconds"] == 250
    assert client.calls[8][1]["text"] == "Loaded"
    assert capsys.readouterr().out == ""


def test_upload_resolves_paths_in_caller_and_refuses_missing_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class StubClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []

        def call_tool(self, name: str, args: dict[str, object], **_transport: object) -> str:
            self.calls.append((name, args))
            return "uploaded\n"

    class Agent:
        thread = "research"

    client = StubClient()
    agent = Agent()
    agent.stub_client = client
    backend = LocalBridgeBackend(agent, client=client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    backend.display_name = "Stub"
    agent.browser_backend = backend
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: agent)
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "b.txt").write_text("b")
    monkeypatch.chdir(tmp_path)
    thread = Thread("research")

    # The bridge runs in another process with its own working directory.
    thread.upload("@e3", ["a.txt", "b.txt"])
    assert client.calls[-1][1]["paths"] == [str(tmp_path / "a.txt"), str(tmp_path / "b.txt")]

    with pytest.raises(FileNotFoundError, match="missing.txt"):
        thread.upload("@e3", "missing.txt")
    assert len(client.calls) == 1


def test_evaluate_preserves_scalar_string_types_and_rejects_malformed_local_value(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    values = iter([json.dumps("123"), json.dumps("true"), json.dumps("null"), json.dumps({"x": 1}), "not-json"])

    class StubClient:
        def call_tool(self, name: str, args: dict[str, object]) -> str:
            return next(values) + "\n"

    class Agent:
        thread = "research"

    client = StubClient()
    agent = Agent()
    agent.stub_client = client
    backend = LocalBridgeBackend(agent, client=client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    backend.display_name = "Stub"
    agent.browser_backend = backend
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: agent)
    thread = Thread("research")

    assert thread.evaluate("1") == "123"
    assert thread.evaluate("2") == "true"
    assert thread.evaluate("3") == "null"
    assert thread.evaluate("4") == {"x": 1}
    with pytest.raises(SurfAgentError, match="invalid"):
        thread.evaluate("5")


def test_malformed_local_state_is_not_treated_as_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class StubClient:
        def call_tool_if_running(self, name: str, args: dict[str, object]) -> str:
            return "not-json"

    class Agent:
        thread = "research"

    client = StubClient()
    agent = Agent()
    agent.stub_client = client
    backend = LocalBridgeBackend(agent, client=client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    backend.display_name = "Stub"
    agent.browser_backend = backend
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: agent)

    with pytest.raises(SurfAgentError, match="invalid state"):
        Thread("research").is_open()


def test_emit_separates_unterminated_snapshots_without_changing_the_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_backend(monkeypatch, FakeBackend([], []))
    thread = Thread("research")
    first = capture("first")
    output = io.StringIO()

    thread.emit(first, sink=output)
    thread.emit(capture("second"), full=True, sink=output)

    assert [body for _, body in observation_frames(output.getvalue())] == ["first\n", "second\n"]
    assert first.text == "first"


def test_interleaved_handles_and_sinks_reference_their_successful_observation(monkeypatch):
    backend = FakeBackend([], [])
    use_backend(monkeypatch, backend)
    first, other = Thread("first"), Thread("other")
    before = capture("".join(f"stable line {index}\n" for index in range(220)))
    changed = capture(before.text.replace("stable line 100", "changed line"))
    first_sink, other_sink, diff_sink = io.StringIO(), io.StringIO(), io.StringIO()
    assert first.emit(before, sink=first_sink) is None
    other.emit(before, sink=other_sink)
    first.emit(changed, sink=diff_sink)
    first_id, _ = observation_frames(first_sink.getvalue())[0]
    other_id, _ = observation_frames(other_sink.getvalue())[0]
    diff_id, body = observation_frames(diff_sink.getvalue())[0]
    assert (other_id, diff_id) == (first_id + 1, first_id + 2)
    assert body.startswith(f"--- observation {first_id}\n+++ observation {diff_id}\n")
    assert "+changed line\n" in body
    assert backend.capture_calls == 0


@pytest.mark.parametrize("text", ["", "unterminated", "terminated\n"])
def test_full_and_empty_observations_have_exact_boundaries(monkeypatch, text):
    use_backend(monkeypatch, FakeBackend([], []))
    thread = Thread("hidden-name")
    snapshot = capture(text)
    output = io.StringIO()
    thread.emit(snapshot, full=True, sink=output)
    number, body = observation_frames(output.getvalue())[0]
    expected_body = text if text.endswith("\n") else text + "\n"
    assert body == expected_body
    assert output.getvalue() == f"--- BEGIN observation {number} ---\n{expected_body}--- END observation {number} ---\n"
    assert snapshot.text == text


def test_stdout_mixed_with_print_and_fallback_nochange_full_are_framed(monkeypatch, capsys):
    use_backend(monkeypatch, FakeBackend([], []))
    thread = Thread("research")
    print("before")
    thread.emit(capture("first"))
    print("between")
    thread.emit(capture("first"))
    thread.emit(capture("replacement"))
    thread.emit(capture("replacement"), full=True)
    print("after")
    output = capsys.readouterr().out
    frames = observation_frames(output)
    assert len(frames) == 4
    assert frames[1][1] == f"--- observation {frames[0][0]}\n+++ observation {frames[1][0]}\n# snapshot-diff: no changes\n"
    assert frames[2][1].startswith("# snapshot fallback:")
    assert frames[2][1].endswith("replacement\n")
    assert frames[3][1] == "replacement\n"
    assert output.startswith("before\n--- BEGIN observation ")
    assert f"--- END observation {frames[0][0]} ---\nbetween\n" in output
    assert output.endswith(f"--- END observation {frames[-1][0]} ---\nafter\n")


@pytest.mark.parametrize("failure", ["raise", "short", "none"])
def test_failed_frames_consume_ids_without_advancing_baseline(monkeypatch, failure):
    use_backend(monkeypatch, FakeBackend([], []))
    thread = Thread("research")
    before = capture("".join(f"stable line {index}\n" for index in range(220)))
    failed = capture(before.text.replace("stable line 100", "failed change"))
    after = capture(before.text.replace("stable line 101", "successful change"))
    initial, final = io.StringIO(), io.StringIO()
    thread.emit(before, sink=initial)
    attempted = []

    class FailingSink:
        def write(self, value):
            attempted.append(value)
            if failure == "raise":
                raise OSError("partially written output")
            return len(value) - 1 if failure == "short" else None

    with pytest.raises((OSError, SurfAgentError)):
        thread.emit(failed, sink=FailingSink())
    thread.emit(after, sink=final)
    before_id, _ = observation_frames(initial.getvalue())[0]
    failed_id, _ = observation_frames(attempted[0])[0]
    after_id, body = observation_frames(final.getvalue())[0]
    assert (failed_id, after_id) == (before_id + 1, before_id + 2)
    assert body.startswith(f"--- observation {before_id}\n+++ observation {after_id}\n")
    assert "failed change" not in body
    assert "+successful change" in body


@pytest.mark.parametrize("mode", ["full", "nochange", "fallback"])
def test_every_successful_frame_becomes_the_next_diff_identity(monkeypatch, mode):
    use_backend(monkeypatch, FakeBackend([], []))
    thread = Thread("research")
    original = capture("".join(f"stable line {index}\n" for index in range(220)))
    thread.emit(original, sink=io.StringIO())
    baseline = capture(original.text, page_id=2 if mode == "fallback" else 1)
    baseline_output = io.StringIO()
    thread.emit(baseline, full=mode == "full", sink=baseline_output)
    baseline_id, _ = observation_frames(baseline_output.getvalue())[0]
    changed = capture(baseline.text.replace("stable line 100", "changed line"), page_id=baseline.page_id)
    output = io.StringIO()
    thread.emit(changed, sink=output)
    current_id, body = observation_frames(output.getvalue())[0]
    assert body.startswith(f"--- observation {baseline_id}\n+++ observation {current_id}\n")


def test_interleaved_unchanged_observation_identifies_its_nonadjacent_baseline(monkeypatch):
    use_backend(monkeypatch, FakeBackend([], []))
    first, other = Thread("first"), Thread("other")
    value = capture("unchanged")
    output = io.StringIO()
    first.emit(value, sink=output)
    other.emit(capture("unrelated"), sink=output)
    first.emit(value, sink=output)
    frames = observation_frames(output.getvalue())
    assert frames[2][1] == f"--- observation {frames[0][0]}\n+++ observation {frames[2][0]}\n# snapshot-diff: no changes\n"


def test_unterminated_changed_lines_remain_separate_in_unified_diff(monkeypatch):
    use_backend(monkeypatch, FakeBackend([], []))
    thread = Thread("research")
    prefix = "".join(f"stable line {index}\n" for index in range(220))
    before, after = capture(prefix + "old"), capture(prefix + "new")
    thread.emit(before, sink=io.StringIO())
    output = io.StringIO()
    thread.emit(after, sink=output)
    _, body = observation_frames(output.getvalue())[0]
    assert "-old\n\\ No newline at end of file\n+new\n\\ No newline at end of file\n" in body
    assert before.text == prefix + "old"
    assert after.text == prefix + "new"


@pytest.mark.parametrize("action", ["open", "back", "close"])
def test_lifecycle_actions_clear_snapshot_and_observation_identity(monkeypatch, action):
    from unittest.mock import Mock

    agent = Mock()
    agent.browser_backend.close.return_value = 0
    agent.browser_backend.open.return_value = "opened https://example.test/\n"
    agent.browser_backend.back.return_value = "opened https://example.test/\n"
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda name: agent)
    thread = Thread("research")
    before = capture("".join(f"stable line {index}\n" for index in range(220)))
    after = capture(before.text.replace("stable line 100", "changed line"))
    thread.emit(before, sink=io.StringIO())
    arguments = ["https://example.test/"] if action == "open" else []
    getattr(thread, action)(*arguments)
    output = io.StringIO()
    thread.emit(after, sink=output)
    assert observation_frames(output.getvalue())[0][1] == after.text


def test_fresh_script_starts_observation_numbers_at_one():
    script = """
import surf_agent.thread as module
from surf_agent import Thread, Snapshot
module._create_agent = lambda name: None
Thread('one').emit(Snapshot('hello', None, None, None, None, None))
Thread('two').emit(Snapshot('world', None, None, None, None, None))
"""
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True, timeout=5)
    assert observation_frames(result.stdout) == [(1, "hello\n"), (2, "world\n")]


def test_is_open_does_not_start_missing_local_bridge(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class StubClient:
        def __init__(self) -> None:
            self.running_checks = 0
            self.started_calls = 0

        def call_tool_if_running(self, name: str, args: dict[str, object]) -> str | None:
            self.running_checks += 1
            assert name == "state"
            return None

        def call_tool(self, name: str, args: dict[str, object]) -> str:
            self.started_calls += 1
            raise AssertionError("state query must not start the bridge")

    class Agent:
        thread = "research"

    client = StubClient()
    agent = Agent()
    agent.stub_client = client
    backend = LocalBridgeBackend(agent, client=client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    backend.display_name = "Stub"
    agent.browser_backend = backend
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: agent)

    assert Thread("research").is_open() is False
    assert client.running_checks == 1
    assert client.started_calls == 0


def test_responses_list_entries_and_response_body_refuses_omitted_bodies(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {"key": "r1", "method": "GET", "status": 200, "url": "https://site.test/api", "content_type": "application/json", "size": 9}
    replies = {
        ("responses", None): {"responses": [{**entry, "shape": {"a": "int"}}]},
        ("response-body", "r1"): {**entry, "body": {"a": 1}},
        ("response-body", "r2"): {**entry, "key": "r2", "body_omitted": "too_large", "body": None},
    }

    class StubClient:
        def call_tool(self, name: str, args: dict[str, object]) -> str:
            return json.dumps(replies[name, args.get("key")]) + "\n"

    class Agent:
        thread = "research"

    agent = Agent()
    agent.stub_client = StubClient()
    backend = LocalBridgeBackend(agent, client=agent.stub_client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    agent.browser_backend = backend
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: agent)
    thread = Thread("research")

    assert thread.responses() == [{**entry, "shape": {"a": "int"}}]
    assert thread.response_body("r1") == {"a": 1}
    with pytest.raises(SurfAgentError, match="r2.*too_large"):
        thread.response_body("r2")


@dataclass
class ClickAtBackend:
    points: list[tuple[object, object]]

    def click_at(self, x: float, y: float) -> str:
        self.points.append((x, y))
        return "clicked\n"


def test_click_at_passes_screenshot_point_through_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    class StubClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []

        def call_tool(self, name: str, args: dict[str, object], **_transport: object) -> str:
            self.calls.append((name, args))
            return f"{name} ok\n"

    class Agent:
        thread = "research"

    client = StubClient()
    agent = Agent()
    agent.stub_client = client
    backend = LocalBridgeBackend(agent, client=client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    backend.display_name = "Stub"
    agent.browser_backend = backend
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: agent)

    assert Thread("research").click_at(412.5, 0) == "click-at ok\n"

    assert [(name, args["x"], args["y"]) for name, args in client.calls] == [("click-at", 412.5, 0)]


@pytest.mark.parametrize(
    ("x", "y"),
    [
        (-1, 10),
        (10, -0.5),
        ("10", 10),
        (10, None),
        (float("nan"), 10),
    ],
)
def test_click_at_rejects_negative_or_non_numeric_point_before_the_browser(
    monkeypatch: pytest.MonkeyPatch, x: object, y: object
) -> None:
    backend = ClickAtBackend([])
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: FakeAgent(backend))

    # The contract names no exception type; any deliberate input error is acceptable.
    with pytest.raises((TypeError, ValueError, SurfAgentError)):
        Thread("research").click_at(x, y)  # type: ignore[arg-type]

    assert backend.points == []


def stub_local_backend(monkeypatch: pytest.MonkeyPatch, action_output: str = "click ok\n"):
    class StubClient:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, object]]] = []

        def call_tool(self, name: str, args: dict[str, object], **_transport: object) -> str:
            self.calls.append((name, args))
            return action_output

    class Agent:
        thread = "research"

    client = StubClient()
    agent = Agent()
    agent.stub_client = client
    backend = LocalBridgeBackend(agent, client=client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    backend.display_name = "Stub"
    agent.browser_backend = backend
    monkeypatch.setattr("surf_agent.thread._create_agent", lambda _name: agent)
    return client


def test_action_prints_each_line_after_the_first_to_stderr_and_returns_everything(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output = 'click ok\ndialog confirm "Sure?": dismissed\nnavigated to http://x/y: HTTP 404\n'
    stub_local_backend(monkeypatch, output)

    assert Thread("research").click("@button") == output

    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == (
        'Thread("research"): dialog confirm "Sure?": dismissed\n'
        'Thread("research"): navigated to http://x/y: HTTP 404\n'
    )


def test_action_with_only_a_status_line_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub_local_backend(monkeypatch, "click ok\n")

    Thread("research").click("@button")

    assert capsys.readouterr() == ("", "")


def test_action_output_is_split_only_on_newlines(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    stub_local_backend(monkeypatch, 'click ok\ndialog alert "a\u2028b": dismissed\n')

    Thread("research").click("@button")

    assert capsys.readouterr().err == 'Thread("research"): dialog alert "a\u2028b": dismissed\n'


def test_failed_action_prints_its_page_events_and_reraises_the_same_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    error = BridgeToolError(backend_label="Stub", tool_name="click", detail="boom", page_events="dialog alert \"x\": dismissed\n")

    class FailingBackend(FakeBackend):
        def click(self, target: str) -> str:
            raise error

    use_backend(monkeypatch, FailingBackend([], []))

    with pytest.raises(BridgeToolError) as raised:
        Thread("research").click("@button")

    assert raised.value is error
    assert capsys.readouterr().err == 'Thread("research"): dialog alert "x": dismissed\n'


def test_answer_dialog_sends_the_answer_for_its_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    client = stub_local_backend(monkeypatch, 'answered prompt "Name?": accepted with "Grace"\n')

    output = Thread("research").answer_dialog(True, prompt_text="Grace")
    Thread("research").answer_dialog(False)

    assert output == 'answered prompt "Name?": accepted with "Grace"\n'
    assert client.calls == [
        ("answer-dialog", {"thread": "research", "accept": True, "prompt_text": "Grace"}),
        ("answer-dialog", {"thread": "research", "accept": False, "prompt_text": None}),
    ]


@pytest.mark.parametrize(
    ("accept", "prompt_text"),
    [(1, None), ("yes", None), (None, None), (True, 5), (False, b"text")],
    ids=["int-accept", "str-accept", "none-accept", "int-text", "bytes-text"],
)
def test_answer_dialog_rejects_bad_arguments_before_sending(monkeypatch: pytest.MonkeyPatch, accept: object, prompt_text: object) -> None:
    client = stub_local_backend(monkeypatch)

    with pytest.raises(TypeError):
        Thread("research").answer_dialog(accept, prompt_text=prompt_text)  # type: ignore[arg-type]

    assert client.calls == []


def test_page_loading_calls_get_twenty_seconds_more_transport_time_and_other_calls_none() -> None:
    from surf_agent.backends.base import WaitConditions
    from surf_agent.constants import PAGE_LOAD_TIMEOUT_MS

    class StubClient:
        def __init__(self) -> None:
            self.extra_timeouts: dict[str, float] = {}

        def call_tool(self, name: str, args: dict[str, object], *, extra_timeout_s: float = 0.0) -> str:
            self.extra_timeouts[name] = extra_timeout_s
            return f"{name} ok\n"

    class Agent:
        thread = "research"

    client = StubClient()
    backend = LocalBridgeBackend(Agent(), client=client, welcome_url=lambda: "about:blank")
    backend.client_attr = "stub_client"
    backend.display_name = "Stub"

    backend.new()
    backend.open("https://example.com/", timeout_ms=5_000)
    backend.back()
    backend.click("e1")
    backend.click_at(1, 2)
    backend.fill("e1", "text")
    backend.upload("e1", ["/tmp/file"])
    backend.type_text("text")
    backend.press("Enter")
    backend.scroll("down")
    backend.snapshot()
    backend.text()
    backend.evaluate("1")
    backend.focus()
    backend.answer_dialog(True, None)
    backend.sleep_ms(1_500)
    backend.wait_for(WaitConditions(text="done", timeout_ms=3_000))

    # Each call keeps the time the bridge holds its response; new, open and back add the
    # 20 s a page load may wait for its site's slot.
    page_load_s = PAGE_LOAD_TIMEOUT_MS / 1000
    assert client.extra_timeouts == {
        "new": page_load_s + 20.0,
        "open": 5.0 + 20.0,
        "back": page_load_s + 20.0,
        "click": 0.0,
        "click-at": 0.0,
        "fill": 0.0,
        "upload": 0.0,
        "type": 0.0,
        "press": 0.0,
        "scroll": 0.0,
        "snapshot": 0.0,
        "text": 0.0,
        "eval": 0.0,
        "focus": 0.0,
        "answer-dialog": 0.0,
        "sleep": 1.5,
        "wait-for": 3.0,
    }
