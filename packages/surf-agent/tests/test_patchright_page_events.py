"""Live contract: what a page did during an action is reported (issue #90), and a question it asks is held (issue #97).

An alert or beforeunload is answered by Surf and reported, as an error page is. A confirm or
prompt on a page a thread holds stays open: the call that met it raises `dialog_open`, every
call of the thread's family fails fast until `answer-dialog` answers it, and the page then
continues from the question.

Local pages only; never loads a remote site.
"""

from __future__ import annotations

import asyncio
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
SLOW_BODY_DELAY_S = 0.15
# The bridge's wait for a popup an action opened (POPUP_REPORT_TIMEOUT_S).
POPUP_WAIT_S = 3.0
LATE_POPUP_DELAY_S = 0.5
# Long enough for the opener's click to be inside its popup wait.
SIBLING_STARTS_AFTER_S = 0.5
# Long enough for an abandoned open to reopen its window, as it did before the fix.
ABANDONED_CALL_GRACE_MS = 1500
MUTATE_THEN_CONFIRM = (
    "() => { document.body.dataset.count = String(Number(document.body.dataset.count || 0) + 1); "
    "return confirm('Mutate?') }"
)
DIALOG_FLOOD_SIZE = 25
REPORTED_PER_PAGE = 20

PAGES = {
    "/dialogs.html": """<title>Dialogs</title>
<button id="confirm" onclick="fetch('/log?asked'); const r = confirm('Delete it?'); fetch('/log?resolved'); document.body.dataset.seen = JSON.stringify(r)">confirm</button>
<button id="prompt" onclick="document.body.dataset.seen = JSON.stringify(prompt('Your name?', 'Ada'))">prompt</button>
<button id="chain" onclick="if (confirm('First?')) document.body.dataset.seen = JSON.stringify(confirm('Second?'))">chain</button>
<button id="leave" onclick="if (confirm('Leave?')) location = '/missing.html'">leave</button>
<button id="popup-ask" onclick="window.open('/asking.html', 'asking', 'popup,width=400,height=400')">popup ask</button>
<button id="later" onclick="setTimeout(() => alert('too late'), 300)">later</button>
<button id="flood" onclick="for (let i = 0; i < %(flood)d; i++) alert('n' + i)">flood</button>
<button id="silent" onclick="alert('')">silent</button>
<button id="alerting" onclick="window.open('/alerting.html', 'w', 'popup,width=400,height=400')">alerting</button>
<button id="signin" onclick="window.open('/login.html', 'login', 'popup,width=400,height=400')">sign in</button>
<button id="alert-soon" onclick="setTimeout(() => alert('Soon'), 200)">alert soon</button>
<button id="confirm-soon" onclick="setTimeout(() => { document.body.dataset.seen = JSON.stringify(confirm('Later?')) }, 200)">confirm soon</button>
<button id="navigate" onclick="if (confirm('Navigate?')) location.href = '/slow'">navigate</button>
<button id="popup-ask-now" onclick="window.open('/late-popup.html', 'p', 'popup,width=400,height=400'); confirm('Proceed?')">popup then ask</button>
<button id="popup-ask-chained" onclick="window.open('/late-popup.html', 'p', 'popup,width=400,height=400'); if (confirm('First?')) confirm('Second?')">popup then chain</button>
<button id="popup-two" onclick="window.open('/late-popup.html?1', 'p1', 'popup,width=400,height=400'); setTimeout(() => window.open('/late-popup.html?2', 'p2', 'popup,width=400,height=400'), 150)">two popups</button>
<button id="popup-nothing" onclick="window.open('/nocontent', 'p', 'popup,width=400,height=400')">popup nothing</button>
<button id="popup-finish" onclick="window.open('/finishing.html', 'finishing', 'popup,width=400,height=400')">popup finish</button>
<a id="newtab-missing" target="_blank" href="/missing.html">new tab missing</a>
<a id="newtab-redirect" target="_blank" href="/redirect-missing">new tab redirect</a>
<button id="open-missing" onclick="window.open('/missing.html')">open missing</button>
<button id="open-blank-then-missing" onclick="const w = window.open(''); w.location = '/missing.html'">open blank then missing</button>
<button id="alerting-closing" onclick="window.open('/alerting-closing.html')">alerting closing</button>
<a id="missing" href="/missing.html">missing</a>
<a id="fine" href="/plain.html">fine</a>""" % {"flood": DIALOG_FLOOD_SIZE},
    "/login.html": """<title>Login</title>
<button id="expire" onclick="alert('Expired'); window.close()">expire</button>
<button id="expire-soon" onclick="setTimeout(() => { alert('Expired'); window.close() }, 50)">expire soon</button>""",
    "/asking.html": """<title>Asking</title>
<button id="ask" onclick="document.body.dataset.seen = JSON.stringify(confirm('Popup asks?'))">ask</button>""",
    "/alerting.html": "<title>Alerting</title><script>alert('Session expired')</script>",
    "/alerting-closing.html": "<title>AlertingClosing</title><script>alert('Session expired'); window.close()</script>",
    "/onload-confirm.html": "<title>OnLoad</title><script>confirm('Load?')</script>",
    "/finishing.html": """<title>Finishing</title>
<button id="finish" onclick="if (confirm('Finish?')) { alert('Token expired!'); window.close() }">finish</button>""",
    "/plain.html": "<title>Plain</title>plain",
    "/loading.html": "<title>Loading</title><script>confirm('Continue load?')</script><script src=\"/slow-app.js\"></script>",
    "/form.html": """<title>Form</title>
<form action="/arrive" onsubmit="return confirm('Send?')"><button id="send">send</button></form>""",
    # Records every pageshow so a test can tell a BFCache restore (persisted) from a fresh load.
    "/from.html": """<title>From</title><a id="next" href="/back.html">next</a>
<script>
addEventListener('pageshow', e => {
  const shows = JSON.parse(document.body.dataset.shows || '[]'); shows.push(e.persisted)
  document.body.dataset.shows = JSON.stringify(shows)
})
</script>""",
    "/back.html": """<title>Back</title>
<button id="back" onclick="if (confirm('Back?')) history.back()">back</button>""",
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
        if self.path == "/redirect-missing":
            self.send_response(302)
            self.send_header("Location", "/missing.html")
            self.end_headers()
            return
        if self.path == "/slow":
            self.send_slow_page(b"<title>Slow</title><script>alert('Alert!'); confirm('Step 2?')</script>")
            return
        if self.path.split("?")[0] == "/late-popup.html":
            # The popup's first navigation commits well after the answer would otherwise return.
            time.sleep(LATE_POPUP_DELAY_S)
            self.send_bytes(b"<title>Late</title>late", "text/html")
            return
        if self.path == "/nocontent":
            self.send_response(204)
            self.end_headers()
            return
        if self.path == "/slow-app.js":
            time.sleep(SLOW_BODY_DELAY_S)
            self.send_bytes(b"alert('App initialized')", "text/javascript")
            return
        if self.path == "/csp.html":
            self.send_csp_page()
            return
        if self.path.startswith("/arrive"):
            self.send_slow_page(b"<title>Arrived</title><script>alert('Arrived')</script>")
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

    def send_bytes(self, body: bytes, content_type: str):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_csp_page(self):
        # Chrome never caches a non-200 page in the back/forward cache (no-store alone no longer
        # keeps it out), so `back` reloads it; two chunks keep it loading when it commits.
        self.send_response(203)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'nonce-ok'")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(b"<title>Csp</title>first")
        self.wfile.flush()
        time.sleep(SLOW_BODY_DELAY_S)
        self.wfile.write(b" second")
        self.close_connection = True

    def send_slow_page(self, body: bytes):
        # Headers first, the body later: the answer must wait for domcontentloaded, not for the response head.
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.flush()
        time.sleep(SLOW_BODY_DELAY_S)
        self.wfile.write(body)
        self.close_connection = True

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


def listed_threads(runtime) -> list[str]:
    return [row["thread"] for row in json.loads(runtime.call("list", {"thread": "app"}))["pages"]]


@pytest.mark.parametrize(
    ("selector", "questions_before_the_last"),
    [("#popup-ask-now", 0), ("#popup-ask-chained", 1)],
    ids=["single", "chained"],
)
def test_an_answer_announces_and_lists_a_popup_opened_just_before_the_question(  # noqa: F811
    launch, site, selector, questions_before_the_last
):
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup then question"):
        open_dialogs_page(runtime, site)
        ask_confirm(runtime, selector)
        for _ in range(questions_before_the_last):
            with pytest.raises(BridgeCodedError) as chained:
                answer(runtime, True)
            assert chained.value.code == ErrorCode.DIALOG_OPEN
        output = answer(runtime, True)
        assert f'opened popup Thread("app/1"): {site}/late-popup.html' in output
        assert "app/1" in listed_threads(runtime)


def test_a_popup_that_never_loads_costs_only_the_action_that_opened_it(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup without a page"):
        open_dialogs_page(runtime, site)
        click(runtime, "#popup-nothing")
        started = time.monotonic()
        runtime.call("sleep", {"thread": "app", "milliseconds": 0})
        assert time.monotonic() - started < POPUP_WAIT_S / 2


def test_a_popup_opened_while_the_action_waits_for_an_earlier_popup_is_announced_too(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup during popup wait"):
        open_dialogs_page(runtime, site)
        output = click(runtime, "#popup-two")
        assert f'opened popup Thread("app/1"): {site}/late-popup.html?1' in output
        assert f'opened popup Thread("app/2"): {site}/late-popup.html?2' in output
        assert {"app/1", "app/2"} <= set(listed_threads(runtime))


def test_an_action_on_a_sibling_thread_does_not_wait_for_a_popup_another_call_opened(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "sibling during popup wait"):
        open_dialogs_page(runtime, site)
        click(runtime, "#signin")

        async def sibling_while_opener_waits() -> float:
            opener = asyncio.ensure_future(runtime.runtime.call_async("click", {"thread": "app", "uid": "#popup-nothing"}))
            await asyncio.sleep(SIBLING_STARTS_AFTER_S)
            started = time.monotonic()
            await runtime.runtime.call_async("sleep", {"thread": "app/1", "milliseconds": 0})
            elapsed = time.monotonic() - started
            await opener
            return elapsed

        assert runtime._run(sibling_while_opener_waits()) < POPUP_WAIT_S / 2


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
        assert str(asked).endswith("This call stopped at the question, and part of it may have run: after answering, check the page before repeating it.")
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
        assert str(blocked.value).endswith("This call did not run: repeat it after answering.")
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


def test_an_answer_that_submits_a_form_waits_for_the_destination_page(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "answer then form submit"):
        runtime.call("open", {"thread": "app", "url": f"{site}/form.html"})
        ask_confirm(runtime, "#send")
        output = answer(runtime, True)
        assert 'dialog alert "Arrived": dismissed' in output
        assert json.loads(runtime.call("state", {"thread": "app"}))["url"] == f"{site}/arrive?"


def test_an_answer_to_a_question_asked_while_loading_waits_for_the_page_to_finish_loading(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "answer mid-load"):
        with pytest.raises(BridgeCodedError) as asked:
            runtime.call("open", {"thread": "app", "url": f"{site}/loading.html"})
        assert asked.value.code == ErrorCode.DIALOG_OPEN
        assert 'dialog alert "App initialized": dismissed' in answer(runtime, True)


def test_back_to_a_still_loading_page_that_forbids_eval_returns_without_error(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "back to csp page"):
        runtime.call("open", {"thread": "app", "url": f"{site}/csp.html"})
        runtime.call("open", {"thread": "app", "url": f"{site}/plain.html"})
        runtime.call("back", {"thread": "app"})
        assert json.loads(runtime.call("state", {"thread": "app"}))["url"] == f"{site}/csp.html"


def test_an_answer_that_goes_back_to_a_page_restored_from_the_back_forward_cache_returns_promptly(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "answer then bfcache restore"):
        runtime.call("open", {"thread": "app", "url": f"{site}/from.html"})
        click(runtime, "#next")
        ask_confirm(runtime, "#back")
        started = time.monotonic()
        answer(runtime, True)
        assert time.monotonic() - started < PROMPTLY_S
        assert json.loads(runtime.call("state", {"thread": "app"}))["url"] == f"{site}/from.html"
        shows = json.loads(runtime.call("eval", {"thread": "app", "code": "() => document.body.dataset.shows"}))
        # [false, true]: the first load, then a restore from the cache; a fresh reload would end in false.
        assert json.loads(shows)[-1] is True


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
        assert str(interrupted.value).endswith("This call stopped at the question, and part of it may have run: after answering, check the page before repeating it.")
        assert time.monotonic() - started < PROMPTLY_S + 1.0
        answer(runtime, True)
        assert page_saw(runtime) is True


def test_a_popups_question_blocks_its_opener_and_only_the_popups_own_thread_can_answer_it(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup question"):
        open_dialogs_page(runtime, site)
        click(runtime, "#popup-ask")
        assert 'confirm "Popup asks?"' in str(ask_confirm(runtime, "#ask", thread="app/1"))
        with pytest.raises(BridgeCodedError) as blocked:
            runtime.call("eval", {"thread": "app", "code": "() => 1"})
        assert blocked.value.code == ErrorCode.DIALOG_OPEN
        assert 'Thread("app/1").answer_dialog(' in str(blocked.value)
        with pytest.raises(RuntimeError) as not_asking:
            answer(runtime, True, thread="app")
        assert not isinstance(not_asking.value, BridgeCodedError)
        assert 'Thread("app/1").answer_dialog(' in str(not_asking.value)
        assert answer(runtime, True, thread="app/1").splitlines()[0] == 'answered confirm "Popup asks?": accepted'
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


def test_an_open_interrupted_by_an_on_load_question_does_not_reopen_a_window_after_close(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "abandoned open"):
        runtime.call("open", {"thread": "app", "url": f"{site}/plain.html"})
        with pytest.raises(BridgeCodedError) as asked:
            runtime.call("open", {"thread": "app", "url": f"{site}/onload-confirm.html"})
        assert asked.value.code == ErrorCode.DIALOG_OPEN
        runtime.call("close", {"thread": "app"})
        # Another thread's call runs the bridge's loop; the test driver runs it only during calls.
        runtime.call("sleep", {"thread": "other", "milliseconds": ABANDONED_CALL_GRACE_MS})
        assert json.loads(runtime.call("state", {"thread": "app"}))["open"] is False


def test_an_answer_that_navigates_to_a_slow_page_owns_that_pages_events_and_question(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "answer then slow page"):
        open_dialogs_page(runtime, site)
        ask_confirm(runtime, "#navigate")
        with pytest.raises(BridgeCodedError) as chained:
            answer(runtime, True)
        assert chained.value.code == ErrorCode.DIALOG_OPEN
        assert 'confirm "Step 2?"' in str(chained.value)
        assert 'dialog alert "Alert!": dismissed' in page_events_of(chained.value)


def test_answering_a_popup_that_closes_itself_reports_its_page_events_and_leaves_the_opener_working(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup answer events"):
        open_dialogs_page(runtime, site)
        click(runtime, "#popup-finish")
        assert 'confirm "Finish?"' in str(ask_confirm(runtime, "#finish", thread="app/1"))
        output = answer(runtime, True, thread="app/1")
        assert output.splitlines()[0] == 'answered confirm "Finish?": accepted'
        assert 'dialog alert "Token expired!": dismissed' in output
        assert json.loads(runtime.call("eval", {"thread": "app", "code": "() => 1"})) == 1


@pytest.mark.parametrize(
    ("command", "args"),
    [("answer-dialog", {"accept": True}), ("snapshot", {})],
    ids=["answer-dialog", "snapshot"],
)
def test_a_closed_popup_thread_raises_page_closed_while_its_opener_holds_a_question(launch, site, command, args):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "closed popup in a blocked family"):
        open_dialogs_page(runtime, site)
        click(runtime, "#signin")
        try:
            runtime.call("click", {"thread": "app/1", "uid": "#expire"})
        except BridgeCodedError as failure:
            assert failure.code == ErrorCode.PAGE_CLOSED
        ask_confirm(runtime)
        with pytest.raises(BridgeCodedError) as closed:
            runtime.call(command, {"thread": "app/1", **args})
        assert closed.value.code == ErrorCode.PAGE_CLOSED


def test_an_eval_whose_code_asks_says_to_check_the_page_and_ran_once_after_the_answer(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "eval that asks"):
        runtime.call("open", {"thread": "app", "url": f"{site}/plain.html"})
        with pytest.raises(BridgeCodedError) as asked:
            runtime.call("eval", {"thread": "app", "code": MUTATE_THEN_CONFIRM})
        assert asked.value.code == ErrorCode.DIALOG_OPEN
        assert 'confirm "Mutate?"' in str(asked.value)
        assert "check the page before repeating it" in str(asked.value)
        answer(runtime, True)
        count = runtime.call("eval", {"thread": "app", "code": "() => document.body.dataset.count"})
        assert json.loads(count) == "1"




def open_page_count(runtime) -> int:
    return len([page for page in runtime.browser_or_context.pages if not page.is_closed()])


def wait_until_pages(runtime, count: int, what: str) -> None:
    # Patchright delivers events only while its loop runs, so wait on that loop.
    deadline = time.monotonic() + 10.0
    while open_page_count(runtime) != count:
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        runtime._run(asyncio.sleep(0.05))


# Issue #95: Patchright gives a popup a page only after its first navigation commits, so an
# error page that is the popup's first document used to go unreported. The line belongs to the
# popup's own thread, like any other page event.
@pytest.mark.parametrize(
    ("selector", "final_path"),
    [
        ("#newtab-missing", "/missing.html"),
        ("#open-missing", "/missing.html"),
        ("#newtab-redirect", "/missing.html"),
        ("#open-blank-then-missing", "/missing.html"),
    ],
    ids=["target-blank", "window-open", "redirect", "blank-then-navigate"],
)
def test_a_popups_first_error_page_is_reported_once_on_the_popups_own_thread(launch, site, selector, final_path):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup opening on an error page"):
        open_dialogs_page(runtime, site)
        opener_output = click(runtime, selector)
        line = f"navigated to {site}{final_path}: HTTP 404"
        assert 'opened popup Thread("app/1"): ' in opener_output, opener_output
        assert "HTTP 404" not in opener_output, f"the line belongs to the popup's thread:\n{opener_output}"

        popup_output = runtime.call("scroll", {"thread": "app/1", "direction": "down"})
        assert popup_output.count(line) == 1, f"expected the line exactly once in:\n{popup_output}"
        assert line not in runtime.call("scroll", {"thread": "app/1", "direction": "up"}), "reported twice"


def test_a_popup_that_alerted_and_closed_itself_is_announced_with_its_lines(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "popup that alerts and closes"):
        open_dialogs_page(runtime, site)
        clicked = click(runtime, "#alerting-closing")
        # The popup may close after the click returned; the opener's next action then carries it.
        wait_until_pages(runtime, 1, "the popup to close itself")
        scrolled = runtime.call("scroll", {"thread": "app", "direction": "down"})
        output = clicked + scrolled

        announcement = f'opened and closed popup Thread("app/1"): {site}/alerting-closing.html'
        assert output.count(announcement) == 1, f"expected one announcement in:\n{output}"
        # Announcements end their output, and the popup's own lines follow its announcement.
        announced = clicked if announcement in clicked else scrolled
        assert announced.endswith(f'{announcement}\n  dialog alert "Session expired": dismissed\n'), output
        assert output.count("Session expired") == 1, output
        assert "opened popup" not in output, output
        assert "app/1" not in listed_threads(runtime)

        again = runtime.call("scroll", {"thread": "app", "direction": "up"})
        assert "popup" not in again and "Session expired" not in again, f"announced twice:\n{again}"
