"""Live contract: dialogs and error pages an action caused are answered and reported (issue #90).

Local pages only; never loads a remote site.
"""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from surf_agent.backends.bridge_common import BridgeCodedError
from surf_agent.errors import ErrorCode
from test_patchright_screenshot_zoom import fails_if_still_running_after, launch  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("SURF_TEST_LIVE_PATCHRIGHT") != "1",
    reason="requires installed Chrome and Patchright; set SURF_TEST_LIVE_PATCHRIGHT=1",
)

HUNG_AFTER_S = 90.0
DIALOG_FLOOD_SIZE = 25
REPORTED_PER_PAGE = 20

PAGES = {
    "/dialogs.html": """<title>Dialogs</title>
<button id="confirm" onclick="document.body.dataset.seen = JSON.stringify(confirm('Delete it?'))">confirm</button>
<button id="prompt" onclick="document.body.dataset.seen = JSON.stringify(prompt('Your name?', 'Ada'))">prompt</button>
<button id="later" onclick="setTimeout(() => alert('too late'), 300)">later</button>
<button id="flood" onclick="for (let i = 0; i < %(flood)d; i++) alert('n' + i)">flood</button>
<button id="overwrite" onclick="setTimeout(() => { if (confirm('Overwrite?')) document.title = 'Saved' }, 200)">overwrite</button>
<button id="silent" onclick="alert('')">silent</button>
<button id="signin" onclick="window.open('/login.html', 'login', 'popup,width=400,height=400')">sign in</button>
<a id="missing" href="/missing.html">missing</a>
<a id="fine" href="/plain.html">fine</a>""" % {"flood": DIALOG_FLOOD_SIZE},
    "/login.html": """<title>Login</title>
<button id="expire" onclick="alert('Expired'); window.close()">expire</button>""",
    "/plain.html": "<title>Plain</title>plain",
}


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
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


def test_confirm_is_dismissed_by_default_and_reported(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "dismissed confirm"):
        open_dialogs_page(runtime, site)
        output = click(runtime, "#confirm")
        assert 'dialog confirm "Delete it?": dismissed' in output
        assert page_saw(runtime) is False


@pytest.mark.parametrize(
    ("selector", "flags", "expected_line", "expected_seen"),
    [
        ("#confirm", {}, 'dialog confirm "Delete it?": accepted', True),
        ("#prompt", {"prompt_text": "Grace"}, 'dialog prompt "Your name?": accepted', "Grace"),
        ("#prompt", {}, 'dialog prompt "Your name?": accepted', "Ada"),
    ],
    ids=["confirm", "prompt-with-text", "prompt-default-value"],
)
def test_accept_dialogs_answers_with_acceptance(launch, site, selector, flags, expected_line, expected_seen):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "accepted dialog"):
        open_dialogs_page(runtime, site)
        output = click(runtime, selector, accept_dialogs=True, **flags)
        assert expected_line in output
        assert page_saw(runtime) == expected_seen


def test_acceptance_does_not_outlive_its_call(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "acceptance scope"):
        open_dialogs_page(runtime, site)
        click(runtime, "#confirm", accept_dialogs=True)
        assert page_saw(runtime) is True
        output = click(runtime, "#confirm")
        assert "dismissed" in output
        assert page_saw(runtime) is False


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


def test_a_failed_action_reports_its_page_events_in_the_error(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "failed wait"):
        open_dialogs_page(runtime, site)
        click(runtime, "#overwrite")
        with pytest.raises(BridgeCodedError) as failure:
            runtime.call("wait-for", {"thread": "app", "text": "Saved", "timeoutMs": 1500})
        assert failure.value.code == ErrorCode.WAIT_TIMEOUT
        assert 'dialog confirm "Overwrite?": dismissed' in str(failure.value)


def test_a_popup_that_closes_itself_after_a_dialog_still_reports_it(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "self-closing popup"):
        open_dialogs_page(runtime, site)
        click(runtime, "#signin")
        try:
            reported = runtime.call("click", {"thread": "app/1", "uid": "#expire"})
        except BridgeCodedError as failure:
            assert failure.code == ErrorCode.PAGE_CLOSED
            reported = str(failure)
        assert 'dialog alert "Expired": dismissed' in reported


def test_a_dialog_with_an_empty_message_is_still_quoted(launch, site):  # noqa: F811
    runtime = launch()
    with fails_if_still_running_after(HUNG_AFTER_S, "empty alert"):
        open_dialogs_page(runtime, site)
        assert 'dialog alert "": dismissed' in click(runtime, "#silent")
