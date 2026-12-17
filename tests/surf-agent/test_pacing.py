"""Pacing of actions on public sites (plans/site-pacing.md, Behavior).

No test loads a real site or waits out a real interval: the clock is a number, and the
injected sleep moves it by the slept time. Runtime tests drive `PatchrightRuntime.call_async`
against a fake browser the runtime launches itself, so its listeners are really attached.
Times in assertions are seconds since the test began.
"""

from __future__ import annotations

import asyncio
import json
import time as wall_time
import types

import pytest

import surf_agent.backends.patchright.bridge as bridge
import test_patchright_concurrency as fakes
from surf_agent.backends.bridge_common import CLOSED_TARGET_MESSAGE, BridgeCodedError
from surf_agent.backends.patchright.bridge import PageSlot, PatchrightRuntime
from surf_agent.backends.patchright.pacing import Pacing, site_of
from surf_agent.errors import ErrorCode

# The spec's ranges; a sampler asked for any other range fails the test with a KeyError.
ACTION_GAP_RANGE = (0.4, 1.0)
SITE_LOAD_INTERVAL_RANGE = (2.0, 4.0)
START = 1000.0


class FakeTime:
    """A clock, a sampler with fixed answers, and a sleep that moves the clock by the slept time.

    A sleeper yields before the clock moves, as a real one does, so calls made "at once"
    all see the same instant. While `hold` is set, sleepers stay asleep until `wake()`:
    that is how a test looks at a queue of loads that are still waiting their turn.
    """

    def __init__(self, *, gap: float = 0.7, interval: float = 3.0, real_sleep_s: float = 0.0) -> None:
        self.now = START
        self.sleeps: list[float] = []
        self.samples = {ACTION_GAP_RANGE: gap, SITE_LOAD_INTERVAL_RANGE: interval}
        self.hold = False
        # Wall-clock time each sleep also takes, for what the runtime measures with the real clock.
        self.real_sleep_s = real_sleep_s
        self._asleep: list[tuple[float, asyncio.Event]] = []

    def clock(self) -> float:
        return self.now

    def elapsed(self) -> float:
        return round(self.now - START, 6)

    def sample(self, low: float, high: float) -> float:
        return self.samples[(low, high)]

    async def sleep(self, seconds: float) -> None:
        seconds = round(seconds, 6)
        self.sleeps.append(seconds)
        wake_at = self.now + seconds
        if self.hold:
            woken = asyncio.Event()
            self._asleep.append((seconds, woken))
            await woken.wait()
        else:
            await asyncio.sleep(self.real_sleep_s)
        self.now = max(self.now, wake_at)

    async def asleep(self, count: int) -> None:
        """Returns once count sleepers are held; bound it, as `fakes.bounded` does."""
        while len(self._asleep) < count:
            await asyncio.sleep(0)

    def wake(self, seconds: float | None = None) -> None:
        """Wakes the held sleepers that asked for seconds, or all of them."""
        for slept, woken in self._asleep:
            if seconds is None or slept == seconds:
                woken.set()

    def pacing(self) -> Pacing:
        return Pacing(clock=self.clock, sample=self.sample, sleep=self.sleep)


@pytest.mark.parametrize(
    ("url", "site"),
    [
        ("https://example.com/", "example.com"),
        ("http://www.example.com/a?b=c", "example.com"),
        ("https://docs.example.com:8443/guide", "example.com"),
        ("https://www.bbc.co.uk/news", "bbc.co.uk"),
        # Private suffixes count: each github.io name is its own site.
        ("https://a.github.io/x", "a.github.io"),
        ("https://b.github.io/x", "b.github.io"),
        ("https://WWW.Example.COM/", "example.com"),
        ("file:///home/user/page.html", None),
        ("about:blank", None),
        ("data:text/html,<p>hi</p>", None),
        ("chrome://settings/", None),
        ("ftp://ftp.example.com/file", None),
        ("http://127.0.0.1:8000/", None),
        ("http://[::1]:8000/", None),
        ("http://localhost:3000/", None),
        ("http://app.test/", None),
        ("http://printer.local/", None),
        ("", None),
    ],
)
def test_site_of_is_the_registrable_domain_of_public_http_pages_only(url: str, site: str | None) -> None:
    assert site_of(url) == site


def test_a_host_typed_in_unicode_and_its_punycode_form_are_one_site() -> None:
    assert site_of("https://www.bücher.de/") == site_of("https://www.xn--bcher-kva.de/") == "xn--bcher-kva.de"


# --- Pacing on its own -------------------------------------------------------------------


async def act(pacing: Pacing, time: FakeTime, thread: str, url: str, *, loads: bool = False, takes: float = 0.0) -> None:
    async with pacing.action(thread, url, loads=loads):
        time.now += takes


def test_a_thread_waits_its_gap_after_its_previous_action_ended_and_other_threads_do_not() -> None:
    time = FakeTime(gap=0.7)
    pacing = time.pacing()

    async def scenario() -> None:
        # The gap counts from the action's end, not its start.
        await act(pacing, time, "a", "https://example.com/", takes=5.0)
        time.now += 0.2
        await act(pacing, time, "b", "https://example.com/")
        await act(pacing, time, "a", "https://example.com/")

    asyncio.run(scenario())

    assert time.sleeps == [0.5]


class FakeRequest:
    def __init__(self, url: str, *, navigation: bool) -> None:
        self.url = url
        self.navigation = navigation

    def is_navigation_request(self) -> bool:
        return self.navigation


class EventContext:
    def __init__(self) -> None:
        self.handlers: dict[str, list] = {}

    def on(self, event: str, handler) -> None:
        self.handlers.setdefault(event, []).append(handler)

    async def emit(self, event: str, payload) -> None:
        for handler in self.handlers.get(event, []):
            result = handler(payload)
            if asyncio.iscoroutine(result):
                await result


def test_a_navigation_request_the_browser_sends_pushes_its_site_slot_two_seconds() -> None:
    time = FakeTime()
    pacing = time.pacing()
    context = EventContext()
    pacing.attach(context)

    async def scenario() -> None:
        # A script, an image or an API call is no page load.
        await context.emit("request", FakeRequest("https://example.org/app.js", navigation=False))
        await pacing.load("https://example.org/")
        await context.emit("request", FakeRequest("https://shop.example.com/cart", navigation=True))
        await pacing.load("https://example.com/")

    asyncio.run(scenario())

    assert time.sleeps == [2.0]


def test_a_navigation_request_does_not_shorten_a_slot_already_further_away() -> None:
    time = FakeTime(interval=4.0)
    pacing = time.pacing()
    context = EventContext()
    pacing.attach(context)

    async def scenario() -> None:
        await pacing.load("https://example.com/")
        await context.emit("request", FakeRequest("https://example.com/", navigation=True))
        await pacing.load("https://example.com/")

    asyncio.run(scenario())

    assert time.sleeps == [4.0]


@pytest.mark.parametrize(
    "url",
    ["file:///tmp/page.html", "about:blank", "http://localhost:5173/", "http://127.0.0.1:8000/", "http://app.test/"],
)
def test_loads_and_actions_on_local_pages_never_wait(url: str) -> None:
    time = FakeTime()
    pacing = time.pacing()

    async def scenario() -> None:
        for _ in range(3):
            await act(pacing, time, "a", url, loads=True)
            await pacing.load(url)
            await act(pacing, time, "a", url)

    asyncio.run(scenario())

    assert time.sleeps == []


# --- The runtime, against a fake browser ---------------------------------------------------


class Page(fakes.FakePage):
    def __init__(self, context: Context, target_id: str, url: str = "about:blank") -> None:
        super().__init__(target_id)
        self.context = context
        self.url = url
        self.close_on_load = False
        self.inputs = 0
        self.mouse = types.SimpleNamespace(wheel=self._input)
        self.keyboard = types.SimpleNamespace(press=self._input)

    async def goto(self, url, wait_until=None, timeout=None):
        self.context.loads.append((url, self.context.time.elapsed()))
        if self.close_on_load:
            self.closed = True
            raise RuntimeError(CLOSED_TARGET_MESSAGE)
        self.url = url

    async def go_back(self, wait_until=None, timeout=None):
        self.context.loads.append(("back", self.context.time.elapsed()))

    async def title(self):
        return "title"

    async def _input(self, *args):
        self.inputs += 1


class Session(fakes.FakeSession):
    async def send(self, method, params=None):
        if method != "Target.createTarget":
            return await super().send(method, params)
        context = self.context
        if context.window_creation_takes:
            context.time.now += context.window_creation_takes.pop(0)
        context.created += 1
        page = Page(context, f"target-{context.created}")
        context.pages.append(page)
        return {"targetId": page.target_id}


class Context(fakes.FakeContext, EventContext):
    """The browser the runtime launches: windows open at once unless told to take fake time."""

    def __init__(self, time: FakeTime) -> None:
        fakes.FakeContext.__init__(self)
        EventContext.__init__(self)
        self.time = time
        # (url or "back", when it started), in the order the page loads started.
        self.loads: list[tuple[str, float]] = []
        self.window_creation_takes: list[float] = []
        self.browser = types.SimpleNamespace(new_browser_cdp_session=lambda: Session(self))

    on = EventContext.on

    def new_cdp_session(self, page):
        return Session(self, page)


@pytest.fixture
def launch(tmp_path, monkeypatch):
    """launch(time) -> (runtime, context): a runtime that launches the fake browser on its first call."""

    def launch(time: FakeTime, *, launch_takes: float = 0.0) -> tuple[PatchrightRuntime, Context]:
        context = Context(time)

        class Chromium:
            async def launch_persistent_context(self, **options):
                time.now += launch_takes
                return context

        class Manager:
            async def __aenter__(self):
                return types.SimpleNamespace(chromium=Chromium())

            async def __aexit__(self, *exc):
                pass

        async def capture_default_args(chromium, **options):
            return []

        monkeypatch.setattr(bridge, "async_playwright", Manager)
        monkeypatch.setattr(bridge, "capture_default_args", capture_default_args)
        return PatchrightRuntime(profile_dir=tmp_path / "profile", pacing=time.pacing()), context

    return launch


async def call(runtime: PatchrightRuntime, name: str, thread: str, **args) -> str:
    return await fakes.bounded(runtime.call_async(name, {"thread": thread, **args}))


async def window(runtime: PatchrightRuntime, context: Context, thread: str, url: str = "about:blank") -> Page:
    """Gives thread a window showing url, as if it had been there all along: nothing is paced."""
    await call(runtime, "new", thread)
    page = context.pages[-1]
    page.url = url
    return page


async def queue_loads(runtime: PatchrightRuntime, context: Context, time: FakeTime, url: str, count: int) -> list[asyncio.Task]:
    """count threads open url at once: the first loads, the others stay asleep until `finish`."""
    threads = [f"queued-{index}" for index in range(count)]
    for thread in threads:
        await window(runtime, context, thread)
    time.hold = True
    opens = [asyncio.ensure_future(runtime.call_async("open", {"thread": thread, "url": url})) for thread in threads]
    await fakes.bounded(time.asleep(count - 1))
    return opens


async def finish(time: FakeTime, calls: list[asyncio.Task]) -> None:
    time.hold = False
    time.wake()
    await fakes.bounded(asyncio.gather(*calls))


def test_concurrent_opens_of_one_site_start_an_interval_apart_in_call_order(launch) -> None:
    time = FakeTime(interval=3.0)

    async def scenario():
        runtime, context = launch(time)
        for thread in ("a", "b", "c", "other"):
            await window(runtime, context, thread)
        await fakes.bounded(
            asyncio.gather(
                runtime.call_async("open", {"thread": "a", "url": "https://www.example.com/"}),
                runtime.call_async("open", {"thread": "b", "url": "https://docs.example.com/"}),
                runtime.call_async("open", {"thread": "other", "url": "https://example.org/"}),
                runtime.call_async("open", {"thread": "c", "url": "https://example.com/c"}),
            )
        )
        return context

    context = asyncio.run(scenario())

    assert dict(context.loads) == {
        "https://www.example.com/": 0.0,
        "https://docs.example.com/": 3.0,
        "https://example.com/c": 6.0,
        "https://example.org/": 0.0,
    }


def test_a_slow_launch_and_window_creation_do_not_let_queued_loads_start_together(launch) -> None:
    time = FakeTime(interval=3.0)

    async def scenario():
        runtime, context = launch(time, launch_takes=7.0)
        # The first window is slow to appear, the second is not.
        context.window_creation_takes = [5.0, 0.0]
        await fakes.bounded(
            asyncio.gather(
                runtime.call_async("open", {"thread": "a", "url": "https://example.com/a"}),
                runtime.call_async("open", {"thread": "b", "url": "https://example.com/b"}),
            )
        )
        return context

    context = asyncio.run(scenario())

    # Both windows exist 12 s in; one load starts then, the other an interval later.
    assert sorted(started for _, started in context.loads) == [12.0, 15.0]


def test_back_takes_the_slot_of_its_current_pages_site(launch) -> None:
    time = FakeTime(interval=3.0)

    async def scenario():
        runtime, context = launch(time)
        await window(runtime, context, "a", "https://www.example.com/second")
        await call(runtime, "open", "b", url="https://example.com/")
        await call(runtime, "back", "a")
        await call(runtime, "open", "c", url="https://example.com/c")
        return context

    context = asyncio.run(scenario())

    assert context.loads == [("https://example.com/", 0.0), ("back", 3.0), ("https://example.com/c", 6.0)]


def test_actions_that_load_nothing_wait_for_their_threads_gap_and_never_for_the_sites_slot(launch) -> None:
    time = FakeTime(gap=0.7, interval=3.0)

    async def scenario():
        runtime, context = launch(time)
        page = await window(runtime, context, "a", "https://example.com/")
        # Another thread's load puts the site's next slot 3 s away.
        await call(runtime, "open", "b", url="https://example.com/b")
        await call(runtime, "scroll", "a", direction="down")
        sleeps_after_first_action = list(time.sleeps)
        await call(runtime, "press", "a", key="Enter")
        return page, sleeps_after_first_action

    page, sleeps_after_first_action = asyncio.run(scenario())

    assert sleeps_after_first_action == []
    assert time.sleeps == [0.7]
    assert page.inputs == 2


def test_commands_that_are_not_paced_run_at_once(launch) -> None:
    time = FakeTime()

    async def scenario():
        runtime, context = launch(time)
        await window(runtime, context, "a", "https://example.com/")
        await call(runtime, "scroll", "a", direction="down")
        read = await call(runtime, "eval", "a", code="1")
        await call(runtime, "sleep", "a", milliseconds=1)
        return read

    read = asyncio.run(scenario())

    assert read == "42\n"
    assert time.sleeps == []


def test_actions_on_a_local_page_neither_wait_for_nor_set_the_threads_gap(launch) -> None:
    time = FakeTime()

    async def scenario():
        runtime, context = launch(time)
        page = await window(runtime, context, "a", "http://localhost:5173/")
        await call(runtime, "scroll", "a", direction="down")
        await call(runtime, "scroll", "a", direction="down")
        # The page moves to a public site: its first action there follows no paced action.
        page.url = "https://example.com/"
        await call(runtime, "scroll", "a", direction="down")
        return page

    page = asyncio.run(scenario())

    assert time.sleeps == []
    assert page.inputs == 3


def test_a_popup_thread_keeps_its_own_gap(launch) -> None:
    time = FakeTime(gap=0.7)

    async def scenario():
        runtime, context = launch(time)
        await window(runtime, context, "a", "https://example.com/")
        popup = Page(context, "popup-target", "https://example.com/sign-in")
        context.pages.append(popup)
        runtime.pages["a/1"] = PageSlot(page=popup, page_id=900, target_id=popup.target_id)
        await call(runtime, "scroll", "a", direction="down")
        await call(runtime, "scroll", "a/1", direction="down")
        sleeps_after_first_actions = list(time.sleeps)
        await call(runtime, "scroll", "a/1", direction="down")
        return sleeps_after_first_actions

    sleeps_after_first_actions = asyncio.run(scenario())

    assert sleeps_after_first_actions == []
    assert time.sleeps == [0.7]


def test_a_thread_whose_page_a_person_closed_is_not_paced_by_the_closed_page(launch) -> None:
    time = FakeTime(gap=0.7)

    async def scenario():
        runtime, context = launch(time)
        page = await window(runtime, context, "a", "https://example.com/")
        await call(runtime, "scroll", "a", direction="down")
        page.closed = True
        # Runs in the blank window that replaces the closed page.
        return await call(runtime, "scroll", "a", direction="down")

    output = asyncio.run(scenario())

    assert output.startswith("scrolled")
    assert time.sleeps == []


def question(page: Page) -> types.SimpleNamespace:
    return types.SimpleNamespace(page=page, type="confirm", message="Sure?", default_value="")


async def blocked_by_a_question(runtime: PatchrightRuntime, context: Context) -> str:
    page = await window(runtime, context, "asked", "https://example.com/")
    await call(runtime, "scroll", "asked", direction="down")
    await context.emit("dialog", question(page))
    return "asked"


async def closed_popup_thread(runtime: PatchrightRuntime, context: Context) -> str:
    await window(runtime, context, "root", "https://example.com/")
    return "root/1"


async def just_acted(runtime: PatchrightRuntime, context: Context) -> str:
    await window(runtime, context, "acted", "https://example.com/")
    await call(runtime, "scroll", "acted", direction="down")
    return "acted"


REFUSED_CALLS = [
    pytest.param(blocked_by_a_question, "open", {"url": "https://example.com/next"}, ErrorCode.DIALOG_OPEN, id="question"),
    pytest.param(closed_popup_thread, "open", {"url": "https://example.com/next"}, ErrorCode.PAGE_CLOSED, id="closed-popup"),
    pytest.param(just_acted, "scroll", {"direction": "sideways"}, None, id="invalid-scroll"),
]


@pytest.mark.parametrize(("refused_thread", "command", "args", "code"), REFUSED_CALLS)
def test_a_refused_call_neither_sleeps_nor_takes_a_slot(launch, refused_thread, command, args, code) -> None:
    time = FakeTime(gap=0.7, interval=3.0)

    async def scenario():
        runtime, context = launch(time)
        thread = await refused_thread(runtime, context)
        with pytest.raises(Exception) as refused:
            await call(runtime, command, thread, **args)
        # Had the refused call taken the site's slot, this load would wait for the next one.
        await call(runtime, "open", "next", url="https://example.com/")
        return refused.value

    refused = asyncio.run(scenario())

    if code is None:
        assert "scroll requires direction" in str(refused)
    else:
        assert getattr(refused, "code", refused) is code
    assert time.sleeps == []


@pytest.mark.parametrize(("refused_thread", "command", "args", "code"), REFUSED_CALLS[:2])
def test_site_busy_never_masks_why_a_call_is_refused(launch, refused_thread, command, args, code) -> None:
    time = FakeTime(interval=4.0)

    async def scenario():
        runtime, context = launch(time)
        thread = await refused_thread(runtime, context)
        # Slots 0, 4, ..., 20 s are taken: the next is 24 s away.
        queued = await queue_loads(runtime, context, time, "https://example.com/", 6)
        with pytest.raises(BridgeCodedError) as refused:
            await call(runtime, command, thread, **args)
        await finish(time, queued)
        return refused.value

    refused = asyncio.run(scenario())

    assert refused.code is code


def test_an_open_whose_slot_is_over_twenty_seconds_away_fails_with_site_busy_before_creating_a_window(launch) -> None:
    time = FakeTime(interval=4.0)

    async def scenario():
        runtime, context = launch(time)
        # Loads 4 s apart: six calls arriving at once start at 0, 4, ..., 20 s; a seventh would at 24 s.
        queued = await queue_loads(runtime, context, time, "https://example.com/", 6)
        windows = context.created
        with pytest.raises(BridgeCodedError) as busy:
            await call(runtime, "open", "late", url="https://www.example.com/late")
        windows_after_busy = context.created
        await finish(time, queued)
        sleeps_of_queue = list(time.sleeps)
        # 20 s in. Had the failed call taken the 24 s slot, this load would get the 28 s one.
        await call(runtime, "open", "after", url="https://example.com/after")
        return context, busy.value, windows, windows_after_busy, sleeps_of_queue

    context, busy, windows, windows_after_busy, sleeps_of_queue = asyncio.run(scenario())

    assert busy.code is ErrorCode.SITE_BUSY
    assert ErrorCode.SITE_BUSY.value == "site_busy"
    assert windows_after_busy == windows
    # A slot exactly 20 s away is still waited for.
    assert sleeps_of_queue == [4.0, 8.0, 12.0, 16.0, 20.0]
    assert [url for url, _ in context.loads] == ["https://example.com/"] * 6 + ["https://example.com/after"]
    assert context.loads[-1] == ("https://example.com/after", 24.0)


def api_response(page: Page, url: str) -> types.SimpleNamespace:
    request = types.SimpleNamespace(
        method="GET",
        resource_type="fetch",
        service_worker=None,
        frame=types.SimpleNamespace(page=page),
        timing={"startTime": wall_time.time() * 1000},
    )

    async def body() -> bytes:
        return b"{}"

    return types.SimpleNamespace(request=request, url=url, status=200, headers={"content-type": "application/json"}, body=body)


def test_an_open_refused_with_site_busy_after_waiting_keeps_the_pages_captured_responses(launch) -> None:
    time = FakeTime(gap=0.7, interval=4.0)

    async def scenario():
        runtime, context = launch(time)
        page = await window(runtime, context, "a", "https://example.com/feed")
        await context.emit("response", api_response(page, "https://example.com/api/feed"))
        await call(runtime, "scroll", "a", direction="down")
        await window(runtime, context, "b")
        # Slots 0, 4, ..., 16 s are taken: the next, 20 s away, is still in reach.
        queued = await queue_loads(runtime, context, time, "https://example.com/", 5)
        # a's open waits for the thread's gap first; meanwhile b takes the 20 s slot.
        opening_a = asyncio.ensure_future(call(runtime, "open", "a", url="https://example.com/next"))
        await fakes.bounded(time.asleep(5))
        opening_b = asyncio.ensure_future(call(runtime, "open", "b", url="https://example.com/b"))
        await fakes.bounded(time.asleep(6))
        time.wake(0.7)
        with pytest.raises(BridgeCodedError) as busy:
            await opening_a
        captured = json.loads(await call(runtime, "responses", "a"))["responses"]
        await finish(time, [*queued, opening_b])
        return context, page, busy.value, captured

    context, page, busy, captured = asyncio.run(scenario())

    assert busy.code is ErrorCode.SITE_BUSY
    assert [entry["url"] for entry in captured] == ["https://example.com/api/feed"]
    assert page.url == "https://example.com/feed"
    assert "https://example.com/next" not in dict(context.loads)


def test_opens_reload_into_a_new_window_takes_no_second_slot(launch) -> None:
    time = FakeTime(interval=3.0)

    async def scenario():
        runtime, context = launch(time)
        page = await window(runtime, context, "a")
        # The page closes as its load starts, so open() loads the URL again in a new window.
        page.close_on_load = True
        output = await call(runtime, "open", "a", url="https://example.com/")
        return context, output

    context, output = asyncio.run(scenario())

    assert output.startswith("opened https://example.com/")
    assert context.loads == [("https://example.com/", 0.0), ("https://example.com/", 0.0)]
    assert time.sleeps == []


def test_waiting_for_the_sites_slot_does_not_shorten_the_page_load_timeout(launch) -> None:
    # Each fake sleep also takes longer on the real clock than the whole page-load timeout.
    time = FakeTime(interval=3.0, real_sleep_s=0.3)

    async def scenario():
        runtime, context = launch(time)
        for thread in ("a", "b"):
            await window(runtime, context, thread)
        await call(runtime, "open", "a", url="https://example.com/")
        return await call(runtime, "open", "b", url="https://example.com/b", timeoutMs=200)

    output = asyncio.run(scenario())

    assert time.sleeps == [3.0]
    assert output.startswith("opened https://example.com/b")


def test_the_runtime_counts_navigation_requests_of_the_browser_it_launched(launch) -> None:
    time = FakeTime()

    async def scenario():
        runtime, context = launch(time)
        await window(runtime, context, "a")
        # A load no call of Surf started, such as a link the page followed by itself.
        await context.emit("request", FakeRequest("https://example.com/next", navigation=True))
        await call(runtime, "open", "a", url="https://example.com/")

    asyncio.run(scenario())

    assert time.sleeps == [2.0]
