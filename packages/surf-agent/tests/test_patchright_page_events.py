"""Live contract: what a page did during an action is reported (issue #90), and a question it asks is held (issue #97).

An alert or beforeunload is answered by Surf and reported, as an error page is. A confirm or
prompt on a page a thread holds stays open: the call that met it raises `dialog_open`, every
call of the thread's family fails fast until `answer-dialog` answers it, and the page then
continues from the question.

Local pages only; never loads a remote site.
"""

from __future__ import annotations

import json
import os
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from surf_agent.backends.bridge_common import BridgeCodedError, page_events_of
from surf_agent.errors import ErrorCode
from test_patchright_screenshot_zoom import fails_if_still_running_after, launch  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("SURF_TEST_LIVE_PATCHRIGHT") != "1",
    reason="requires installed Chrome and Patchright; set SURF_TEST_LIVE_PATCHRIGHT=1",
)

HUNG_AFTER_S = 90.0
# Far under ACTION_TIMEOUT_MS (5 s): a held question must interrupt the call, not wait out its timeout.
PROMPTLY_S = 2.0
DIALOG_FLOOD_SIZE = 25
REPORTED_PER_PAGE = 20

PAGES = {
    "/dialogs.html": """<title>Dialogs</title>
<button id="confirm" onclick="fetch('/log?asked'); const r = confirm('Delete it?'); fetch('/log?resolved'); document.body.dataset.seen = JSON.stringify(r)">confirm</button>
<button id="prompt" onclick="document.body.dataset.seen = JSON.stringify(prompt('Your name?', 'Ada'))">prompt</button>
<button id="chain" onclick="if (confirm('First?')) document.body.dataset.seen = JSON.stringify(confirm('Second?'))">chain</button>
<button id="leave" onclick="if (confirm('Leave?')) location = '/missing.html'">leave</button>
<button id="popup-closing" onclick="window.open('/closing.html', 'closing', 'popup,width=400,height=400')">popup closing</button>
<button id="popup-ask" onclick="window.open('/asking.html', 'asking', 'popup,width=400,height=400')">popup ask</button>
<button id="later" onclick="setTimeout(() => alert('too late'), 300)">later</button>
<button id="flood" onclick="for (let i = 0; i < %(flood)d; i++) alert('n' + i)">flood</button>
<button id="silent" onclick="alert('')">silent</button>
<button id="alerting" onclick="window.open('/alerting.html', 'w', 'popup,width=400,height=400')">alerting</button>
<button id="signin" onclick="window.open('/login.html', 'login', 'popup,width=400,height=400')">sign in</button>
<button id="alert-soon" onclick="setTimeout(() => alert('Soon'), 200)">alert soon</button>
<button id="confirm-soon" onclick="setTimeout(() => { document.body.dataset.seen = JSON.stringify(confirm('Later?')) }, 200)">confirm soon</button>
<a id="missing" href="/missing.html">missing</a>
<a id="fine" href="/plain.html">fine</a>""" % {"flood": DIALOG_FLOOD_SIZE},
    "/login.html": """<title>Login</title>
<button id="expire" onclick="alert('Expired'); window.close()">expire</button>
<button id="expire-soon" onclick="setTimeout(() => { alert('Expired'); window.close() }, 50)">expire soon</button>""",
    "/asking.html": """<title>Asking</title>
<button id="ask" onclick="document.body.dataset.seen = JSON.stringify(confirm('Popup asks?'))">ask</button>""",
    "/closing.html": """<title>Closing</title>
<script>setTimeout(() => { if (confirm('Done?')) window.close() }, 600)</script>""",
    "/alerting.html": "<title>Alerting</title><script>alert('Session expired')</script>",
    "/plain.html": "<title>Plain</title>plain",
}

# What the pages told the server, in order: proof of how far a page got.
REQUEST_LOG: list[str] = []


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/log?"):
            REQUEST_LOG.append(self.path.removeprefix("/log?"))
            self.send_response(204)
            self.end_headers()
            return
        template = PAGES.get(self.path.split("?")[0])
        if template is None:
            self.send_error(404)
            return
        body = template.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args):
        pass


@pytest.fixture
def site():
    REQUEST_LOG.clear()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        worker.join(timeout=3)


def open_dialogs_page(runtime, site: str) -> None:
    runtime.call("open", {"thread": "app", "url": f"{site}/dialogs.html"})


def click(runtime, selector: str, **flags) -> str:
    return runtime.call("click", {"thread": "app", "uid": selector, **flags})


def page_saw(runtime):
    # Patchright evaluates in an isolated world: the page hands its answer over through the DOM.
    return json.loads(json.loads(runtime.call("eval", {"thread": "app", "code": "() => document.body.dataset.seen"})))


def ask_confirm(runtime, selector: str = "#confirm", *, thread: str = "app") -> BridgeCodedError:
    """Click a button whose handler asks a question, and return the dialog_open error it raises."""
    with pytest.raises(BridgeCodedError) as asked:
        runtime.call("click", {"thread": thread, "uid": selector})
    assert asked.value.code == ErrorCode.DIALOG_OPEN, str(asked.value)
    return asked.value


def answer(runtime, accept: bool, prompt_text: str | None = None, *, thread: str = "app") -> str:
    return runtime.call("answer-dialog", {"thread": thread, "accept": accept, "prompt_text": prompt_text})


def test_clicking_a_link_to_a_missing_page_reports_http_404(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "404 link"):
        open_dialogs_page(runtime, site)
        output = click(runtime, "#missing")
        assert f"navigated to {site}/missing.html: HTTP 404" in output


def test_opening_a_missing_page_reports_http_404(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "404 open"):
        output = runtime.call("open", {"thread": "app", "url": f"{site}/missing.html"})
        assert f"navigated to {site}/missing.html: HTTP 404" in output


def test_a_successful_page_reports_nothing_extra(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "200 page"):
        open_dialogs_page(runtime, site)
        output = click(runtime, "#fine")
        assert "HTTP" not in output
        assert "dialog" not in output
        assert len(output.strip().splitlines()) == 1


def test_a_dialog_opened_after_the_action_returned_is_reported_by_the_next_action(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "late dialog"):
        open_dialogs_page(runtime, site)
        first = click(runtime, "#later")
        assert "too late" not in first
        # The timer fires while this call runs the event loop.
        later = runtime.call("sleep", {"thread": "app", "milliseconds": 1000})
        assert 'dialog alert "too late": dismissed' in later


def test_events_past_the_per_page_limit_are_counted_in_one_line(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "dialog flood"):
        open_dialogs_page(runtime, site)
        output = click(runtime, "#flood")
        lines = output.strip().splitlines()
        assert sum(line.startswith("dialog alert") for line in lines) == REPORTED_PER_PAGE
        assert lines[-1] == f"{DIALOG_FLOOD_SIZE - REPORTED_PER_PAGE} more page events not shown"


def test_a_popup_that_closes_itself_after_a_dialog_still_reports_it(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "self-closing popup"):
        open_dialogs_page(runtime, site)
        click(runtime, "#signin")
        try:
            reported = runtime.call("click", {"thread": "app/1", "uid": "#expire"})
        except BridgeCodedError as failure:
            assert failure.code == ErrorCode.PAGE_CLOSED
            reported = page_events_of(failure)
        assert 'dialog alert "Expired": dismissed' in reported


def test_a_dialog_with_an_empty_message_is_still_quoted(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "empty alert"):
        open_dialogs_page(runtime, site)
        assert 'dialog alert "": dismissed' in click(runtime, "#silent")


def test_a_popup_that_closed_itself_between_calls_reports_its_dialog_beside_the_page_closed_error(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup closing on a timer"):
        open_dialogs_page(runtime, site)
        click(runtime, "#signin")
        runtime.call("click", {"thread": "app/1", "uid": "#expire-soon"})
        # The loop runs only during calls: let the timer fire and the popup close.
        runtime.call("sleep", {"thread": "app", "milliseconds": 1000})
        with pytest.raises(BridgeCodedError) as failure:
            runtime.call("click", {"thread": "app/1", "uid": "#expire-soon"})
        assert failure.value.code == ErrorCode.PAGE_CLOSED
        assert 'dialog alert "Expired": dismissed' in page_events_of(failure.value)


def test_recorded_lines_move_with_rename_thread(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "rename with pending lines"):
        runtime.call("open", {"thread": "a", "url": f"{site}/dialogs.html"})
        runtime.call("click", {"thread": "a", "uid": "#alert-soon"})
        runtime.call("sleep", {"thread": "other", "milliseconds": 1000})
        runtime.call("rename-thread", {"thread": "a", "destination_thread": "b"})
        output = runtime.call("sleep", {"thread": "b", "milliseconds": 10})
        assert 'dialog alert "Soon": dismissed' in output


def test_a_closed_threads_lines_do_not_reach_a_new_thread_of_the_same_name(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "close with pending lines"):
        runtime.call("open", {"thread": "a", "url": f"{site}/dialogs.html"})
        runtime.call("click", {"thread": "a", "uid": "#alert-soon"})
        runtime.call("sleep", {"thread": "other", "milliseconds": 1000})
        runtime.call("close", {"thread": "a"})
        output = runtime.call("open", {"thread": "a", "url": f"{site}/plain.html"})
        assert "dialog" not in output


def test_a_popup_that_alerts_on_load_reports_it_in_its_first_action(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup alerting on load"):
        open_dialogs_page(runtime, site)
        click(runtime, "#alerting")
        output = runtime.call("scroll", {"thread": "app/1", "direction": "down"})
        assert 'dialog alert "Session expired": dismissed' in output


def test_a_failed_action_carries_its_page_events_beside_an_unchanged_error(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "failed wait"):
        open_dialogs_page(runtime, site)
        click(runtime, "#alert-soon")
        with pytest.raises(BridgeCodedError) as failure:
            runtime.call("wait-for", {"thread": "app", "text": "Never shown", "timeoutMs": 1500})
        assert failure.value.code == ErrorCode.WAIT_TIMEOUT
        assert "Soon" not in str(failure.value)
        assert 'dialog alert "Soon": dismissed' in page_events_of(failure.value)


def test_a_click_on_a_confirm_raises_dialog_open_promptly_and_the_page_stays_unresolved(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "held confirm"):
        open_dialogs_page(runtime, site)
        started = time.monotonic()
        asked = ask_confirm(runtime)
        assert time.monotonic() - started < PROMPTLY_S
        assert 'confirm "Delete it?"' in str(asked)
        assert "do not repeat this call" in str(asked)
        assert not any(entry.startswith("resolved") for entry in REQUEST_LOG)


def test_a_prompt_is_quoted_with_its_default_value(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "held prompt"):
        open_dialogs_page(runtime, site)
        assert 'prompt "Your name?" (default "Ada")' in str(ask_confirm(runtime, "#prompt"))


@pytest.mark.parametrize(
    ("command", "args"),
    [
        ("eval", {"code": "() => 1"}),
        ("snapshot", {}),
        ("click", {"uid": "#fine"}),
    ],
    ids=["eval", "snapshot", "click"],
)
def test_while_a_question_is_held_other_calls_fail_without_running(launch, site, command, args):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "calls while held"):
        open_dialogs_page(runtime, site)
        ask_confirm(runtime)
        started = time.monotonic()
        with pytest.raises(BridgeCodedError) as blocked:
            runtime.call(command, {"thread": "app", **args})
        assert blocked.value.code == ErrorCode.DIALOG_OPEN
        assert "did not run" in str(blocked.value)
        assert time.monotonic() - started < PROMPTLY_S


@pytest.mark.parametrize(
    ("selector", "accept", "prompt_text", "status", "page_saw_value"),
    [
        ("#confirm", True, None, 'answered confirm "Delete it?": accepted', True),
        ("#confirm", False, None, 'answered confirm "Delete it?": dismissed', False),
        ("#prompt", True, None, 'answered prompt "Your name?": accepted with "Ada"', "Ada"),
        ("#prompt", True, "Grace", 'answered prompt "Your name?": accepted with "Grace"', "Grace"),
        ("#prompt", False, None, 'answered prompt "Your name?": dismissed', None),
    ],
    ids=["confirm-accept", "confirm-dismiss", "prompt-default", "prompt-text", "prompt-dismiss"],
)
def test_the_answer_reaches_the_page(launch, site, selector, accept, prompt_text, status, page_saw_value):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "answered question"):
        open_dialogs_page(runtime, site)
        ask_confirm(runtime, selector)
        output = answer(runtime, accept, prompt_text)
        assert output.splitlines()[0] == status
        assert page_saw(runtime) == page_saw_value


def test_a_chained_question_makes_answer_dialog_raise_dialog_open_again(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "chained confirm"):
        open_dialogs_page(runtime, site)
        assert 'confirm "First?"' in str(ask_confirm(runtime, "#chain"))
        with pytest.raises(BridgeCodedError) as chained:
            answer(runtime, True)
        assert chained.value.code == ErrorCode.DIALOG_OPEN
        assert 'confirm "Second?"' in str(chained.value)
        answer(runtime, True)
        assert page_saw(runtime) is True


def test_a_navigation_after_the_answer_is_reported_in_its_output(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "answer then navigate"):
        open_dialogs_page(runtime, site)
        ask_confirm(runtime, "#leave")
        output = answer(runtime, True)
        assert f"navigated to {site}/missing.html: HTTP 404" in output


@pytest.mark.parametrize(
    ("command", "args"),
    [("sleep", {"milliseconds": 1500}), ("wait-for", {"text": "Never shown", "timeoutMs": 3000})],
    ids=["sleep", "wait-for"],
)
def test_a_question_a_timer_opens_after_the_action_interrupts_the_next_call(launch, site, command, args):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "timer question"):
        open_dialogs_page(runtime, site)
        click(runtime, "#confirm-soon")
        started = time.monotonic()
        with pytest.raises(BridgeCodedError) as interrupted:
            runtime.call(command, {"thread": "app", **args})
        assert interrupted.value.code == ErrorCode.DIALOG_OPEN
        assert 'confirm "Later?"' in str(interrupted.value)
        assert "repeat it after answering" in str(interrupted.value)
        assert time.monotonic() - started < PROMPTLY_S + 1.0
        answer(runtime, True)
        assert page_saw(runtime) is True


def test_a_popups_question_blocks_its_opener_and_the_opener_can_answer_it(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup question"):
        open_dialogs_page(runtime, site)
        click(runtime, "#popup-ask")
        assert 'confirm "Popup asks?"' in str(ask_confirm(runtime, "#ask", thread="app/1"))
        with pytest.raises(BridgeCodedError) as blocked:
            runtime.call("eval", {"thread": "app", "code": "() => 1"})
        assert blocked.value.code == ErrorCode.DIALOG_OPEN
        assert "app/1" in str(blocked.value)
        assert answer(runtime, True, thread="app").splitlines()[0] == 'answered confirm "Popup asks?": accepted'
        assert json.loads(runtime.call("eval", {"thread": "app", "code": "() => 1"})) == 1


def test_closing_a_thread_releases_its_question(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "close with held question"):
        open_dialogs_page(runtime, site)
        ask_confirm(runtime)
        runtime.call("close", {"thread": "app"})
        runtime.call("open", {"thread": "app", "url": f"{site}/plain.html"})
        with pytest.raises(RuntimeError) as nothing_to_answer:
            answer(runtime, True)
        assert not isinstance(nothing_to_answer.value, BridgeCodedError)


def test_rename_thread_moves_a_held_question_to_the_new_name(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "rename with held question"):
        runtime.call("open", {"thread": "a", "url": f"{site}/dialogs.html"})
        ask_confirm(runtime, thread="a")
        runtime.call("rename-thread", {"thread": "a", "destination_thread": "b"})
        with pytest.raises(BridgeCodedError) as blocked:
            runtime.call("eval", {"thread": "b", "code": "() => 1"})
        assert blocked.value.code == ErrorCode.DIALOG_OPEN
        assert answer(runtime, True, thread="b").splitlines()[0] == 'answered confirm "Delete it?": accepted'


def test_answering_from_the_opener_a_question_whose_handler_closes_the_popup_succeeds(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup closing after its answer"):
        open_dialogs_page(runtime, site)
        click(runtime, "#popup-closing")
        # The popup's timer fires while this call runs the loop, and its question interrupts the call.
        with pytest.raises(BridgeCodedError) as asked:
            runtime.call("sleep", {"thread": "app", "milliseconds": 3000})
        assert asked.value.code == ErrorCode.DIALOG_OPEN
        assert 'confirm "Done?"' in str(asked.value)
        assert answer(runtime, True, thread="app").splitlines()[0] == 'answered confirm "Done?": accepted'
        assert json.loads(runtime.call("eval", {"thread": "app", "code": "() => 1"})) == 1
