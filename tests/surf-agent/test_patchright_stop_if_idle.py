"""Live contract: `stop-if-idle` stops the browser only when that loses nothing (issue #86).

Local pages only; never loads a remote site. The runtime is driven directly, as
`PatchrightRuntime.call` would, on the loop the `launch` fixture gives it.
"""

from __future__ import annotations

import os

import pytest

from surf_agent.backends.patchright.bridge import PatchrightRuntime
from surf_agent.backends.patchright.constants import CONTEXT_RESTART_REQUIRED
from surf_agent.chrome_lifecycle import find_active_chrome_roots
from surf_agent.errors import ErrorCode
from test_patchright_screenshot_zoom import fails_if_still_running_after, launch, page_value  # noqa: F401

pytestmark = pytest.mark.skipif(
    os.environ.get("SURF_TEST_LIVE_PATCHRIGHT") != "1",
    reason="requires installed Chrome and Patchright; set SURF_TEST_LIVE_PATCHRIGHT=1",
)

HUNG_AFTER_S = 90.0
PAGE_URL = "data:text/html,<title>Local</title>"
OTHER_TAB_URL = "data:text/html,<title>Hand</title>"


@pytest.fixture(autouse=True)
def _fails_instead_of_hanging():
    with fails_if_still_running_after(HUNG_AFTER_S, "stop-if-idle test"):
        yield


def open_tab_no_thread_holds(runtime) -> None:
    """A tab opened straight through Chrome, as a person opening one in Surf's window would."""

    async def create() -> None:
        session = await runtime._popups.watch()
        await session.send("Target.createTarget", {"url": OTHER_TAB_URL})

    runtime._run(create())


def test_refuses_while_a_thread_is_open_and_the_thread_keeps_working(launch):
    runtime = launch()
    runtime.call("open", {"thread": "holder", "url": PAGE_URL})

    with pytest.raises(Exception, match="holder") as refusal:
        runtime.call("stop-if-idle", {})

    assert refusal.value.code == ErrorCode.BROWSER_IN_USE
    assert page_value(runtime, "() => document.title", thread="holder") == "Local"


def test_refuses_while_a_tab_no_thread_holds_is_open(launch):
    runtime = launch()
    runtime.call("open", {"thread": "holder", "url": PAGE_URL})
    open_tab_no_thread_holds(runtime)
    runtime.call("close", {"thread": "holder"})

    with pytest.raises(Exception, match=r"1 other tab") as refusal:
        runtime.call("stop-if-idle", {})

    assert "holder" not in str(refusal.value)
    # The refusal changed nothing: the browser still takes calls.
    runtime.call("open", {"thread": "again", "url": PAGE_URL})
    assert page_value(runtime, "() => document.title", thread="again") == "Local"


def test_stops_a_runtime_with_nothing_open(launch):
    runtime = launch()
    runtime.call("open", {"thread": "holder", "url": PAGE_URL})
    runtime.call("close", {"thread": "holder"})
    profile = runtime.profile_dir

    runtime.call("stop-if-idle", {})

    with pytest.raises(RuntimeError, match=CONTEXT_RESTART_REQUIRED):
        runtime.call("open", {"thread": "late", "url": PAGE_URL})
    assert runtime.browser_or_context is None
    assert find_active_chrome_roots(profile) == []


def test_refuses_when_a_call_arrives_while_it_waits_for_chromes_tab_list(launch):
    runtime = launch()
    arrived = []

    async def lists_tabs_after_a_call_arrives() -> list:
        import asyncio

        # The call counts as in flight as soon as it starts, before Chrome answers.
        arrived.append(asyncio.ensure_future(runtime.runtime.call_async("open", {"thread": "newcomer", "url": PAGE_URL})))
        await asyncio.sleep(0)
        return []

    runtime.runtime._chrome_tabs = lists_tabs_after_a_call_arrives

    with pytest.raises(Exception, match="call"):
        runtime.call("stop-if-idle", {})

    async def finish() -> str:
        return await arrived[0]

    runtime._run(finish())
    assert page_value(runtime, "() => document.title", thread="newcomer") == "Local"


def test_after_a_stop_it_returns_instead_of_refusing(launch):
    runtime = launch()
    runtime.call("open", {"thread": "holder", "url": PAGE_URL})
    runtime.call("stop", {})

    runtime.call("stop-if-idle", {})

    assert runtime.browser_or_context is None


def test_while_already_stopping_it_waits_for_that_stop_instead_of_refusing(launch):
    runtime = launch()
    runtime.call("open", {"thread": "holder", "url": PAGE_URL})
    # A stop begun elsewhere (restart, exit) while the tab is still open.
    runtime.runtime._stopping = True

    runtime.call("stop-if-idle", {})

    assert runtime.browser_or_context is None
