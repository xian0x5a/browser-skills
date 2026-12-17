"""Pacing of actions on public sites (plans/site-pacing.md, Behavior).

Time never really passes here: the clock is a number the tests set, and the recording
sleep either advances it (Pacing on its own) or leaves it frozen (runtime tests, where
every call arrives in the same instant).
"""

from __future__ import annotations

import asyncio
import types

import pytest

import surf_agent.backends.patchright.bridge as bridge
import test_patchright_concurrency as fakes
from surf_agent.backends.bridge_common import BridgeCodedError
from surf_agent.backends.patchright.bridge import PageSlot, PatchrightRuntime
from surf_agent.backends.patchright.pacing import Pacing, site_of
from surf_agent.errors import ErrorCode

# The spec's ranges; a sampler asked for any other range fails the test with a KeyError.
ACTION_GAP_RANGE = (0.4, 1.0)
SITE_LOAD_INTERVAL_RANGE = (2.0, 4.0)
MAX_WAIT_S = 20.0


class FakeTime:
    """A clock the test moves, a sleep that records, and a sampler with fixed answers."""

    def __init__(self, *, gap: float = 0.7, interval: float = 3.0, sleep_advances: bool = True) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []
        self.samples = {ACTION_GAP_RANGE: gap, SITE_LOAD_INTERVAL_RANGE: interval}
        self.sleep_advances = sleep_advances

    def clock(self) -> float:
        return self.now

    def sample(self, low: float, high: float) -> float:
        return self.samples[(low, high)]

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(round(seconds, 6))
        if self.sleep_advances:
            self.now += seconds

    def pacing(self) -> Pacing:
        return Pacing(clock=self.clock, sample=self.sample, sleep=self.sleep)


async def act(pacing: Pacing, thread: str, url: str, *, loads: bool, time: FakeTime | None = None, takes: float = 0.0) -> None:
    async with pacing.turn(thread, url, loads=loads):
        if time is not None:
            time.now += takes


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


def test_a_thread_waits_its_gap_after_its_previous_action_ended_and_other_threads_do_not() -> None:
    time = FakeTime(gap=0.7)
    pacing = time.pacing()

    async def scenario() -> None:
        # The gap counts from the action's end, not its start.
        await act(pacing, "a", "https://example.com/", loads=False, time=time, takes=5.0)
        time.now += 0.2
        await act(pacing, "b", "https://example.com/", loads=False)
        await act(pacing, "a", "https://example.com/", loads=False)

    asyncio.run(scenario())

    assert time.sleeps == [0.5]


def test_page_loads_of_one_site_are_spaced_across_threads_and_subdomains() -> None:
    time = FakeTime(interval=3.0)
    pacing = time.pacing()

    async def scenario() -> None:
        await act(pacing, "a", "https://www.example.com/", loads=True)
        await act(pacing, "other", "https://www.example.org/", loads=True)
        await act(pacing, "b", "https://docs.example.com/", loads=True)

    asyncio.run(scenario())

    assert time.sleeps == [3.0]


def test_an_action_that_loads_no_page_waits_for_the_site_slot_without_taking_it() -> None:
    time = FakeTime(interval=3.0)
    pacing = time.pacing()

    async def scenario() -> None:
        await act(pacing, "a", "https://example.com/", loads=True)
        await act(pacing, "b", "https://example.com/", loads=False)
        # b's click took no slot, so a load right after it starts at once.
        await act(pacing, "c", "https://example.com/", loads=True)

    asyncio.run(scenario())

    assert time.sleeps == [3.0]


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

    def emit(self, event: str, payload) -> None:
        for handler in self.handlers.get(event, []):
            handler(payload)


def test_a_navigation_request_the_browser_sends_pushes_its_site_slot_two_seconds() -> None:
    time = FakeTime()
    pacing = time.pacing()
    context = EventContext()
    pacing.attach(context)

    async def scenario() -> None:
        context.emit("request", FakeRequest("https://example.com/app.js", navigation=False))
        await act(pacing, "a", "https://example.com/", loads=False)
        context.emit("request", FakeRequest("https://shop.example.com/cart", navigation=True))
        await act(pacing, "b", "https://example.com/", loads=False)

    asyncio.run(scenario())

    assert time.sleeps == [2.0]


def test_a_navigation_request_does_not_shorten_a_slot_already_further_away() -> None:
    time = FakeTime(interval=4.0)
    pacing = time.pacing()
    context = EventContext()
    pacing.attach(context)

    async def scenario() -> None:
        await act(pacing, "a", "https://example.com/", loads=True)
        context.emit("request", FakeRequest("https://example.com/", navigation=True))
        await act(pacing, "b", "https://example.com/", loads=True)

    asyncio.run(scenario())

    assert time.sleeps == [4.0]


def test_a_start_more_than_twenty_seconds_away_fails_with_site_busy_and_takes_no_slot() -> None:
    # Clock frozen while the calls pile up: with loads 4 s apart they would start at
    # 0, 4, ..., 20 and 24 s.
    time = FakeTime(interval=4.0, sleep_advances=False)
    pacing = time.pacing()
    ran: list[str] = []

    async def load(thread: str) -> None:
        async with pacing.turn(thread, "https://example.com/", loads=True):
            ran.append(thread)

    async def scenario() -> BridgeCodedError:
        for index in range(6):
            await load(f"t{index}")
        with pytest.raises(BridgeCodedError) as failure:
            await load("late")
        # Had the failed call taken a slot, this one would be 24 s away, not 20.
        time.now += 4.0
        await load("next")
        return failure.value

    failure = asyncio.run(scenario())

    assert failure.code is ErrorCode.SITE_BUSY
    assert ErrorCode.SITE_BUSY.value == "site_busy"
    assert "late" not in ran
    assert time.sleeps == [4.0, 8.0, 12.0, 16.0, MAX_WAIT_S, MAX_WAIT_S]


@pytest.mark.parametrize(
    "url",
    ["file:///tmp/page.html", "about:blank", "http://localhost:5173/", "http://127.0.0.1:8000/", "http://app.test/"],
)
def test_actions_on_local_pages_never_wait(url: str) -> None:
    time = FakeTime()
    pacing = time.pacing()

    async def scenario() -> None:
        for _ in range(3):
            await act(pacing, "a", url, loads=True)
            await act(pacing, "a", url, loads=False)

    asyncio.run(scenario())

    assert time.sleeps == []


# --- The runtime paces its action path -------------------------------------------------


class PacedPage(fakes.FakePage):
    def __init__(self, target_id: str, url: str = "about:blank") -> None:
        super().__init__(target_id)
        self.url = url
        self.loaded: list[str] = []
        self.wheels = 0
        self.mouse = types.SimpleNamespace(wheel=self._wheel)

    async def goto(self, url, wait_until=None, timeout=None):
        self.loaded.append(url)
        self.url = url

    async def title(self):
        return "title"

    async def _wheel(self, x, y):
        self.wheels += 1


def paced_runtime(tmp_path, time: FakeTime, context) -> PatchrightRuntime:
    runtime = PatchrightRuntime(profile_dir=tmp_path / "profile", pacing=time.pacing())
    runtime.browser_or_context = context
    return runtime


def register(runtime: PatchrightRuntime, context, thread: str, url: str = "about:blank") -> PacedPage:
    page = PacedPage(f"existing-{thread}", url)
    context.pages.append(page)
    runtime.pages[thread] = PageSlot(page=page, page_id=len(runtime.pages) + 100, target_id=f"{thread}-target")
    return page


def test_two_threads_opening_one_site_are_spaced_and_unpaced_calls_do_not_wait(tmp_path) -> None:
    time = FakeTime(interval=3.0, sleep_advances=False)

    async def scenario():
        context = fakes.FakeContext()
        runtime = paced_runtime(tmp_path, time, context)
        pages = [register(runtime, context, thread) for thread in ("a", "b")]
        await fakes.bounded(
            asyncio.gather(
                runtime.call_async("open", {"thread": "a", "url": "https://www.example.com/"}),
                runtime.call_async("open", {"thread": "b", "url": "https://docs.example.com/"}),
            )
        )
        sleeps_after_opens = list(time.sleeps)
        read = await fakes.bounded(runtime.call_async("eval", {"thread": "b", "code": "1"}))
        # An action, but not a paced one.
        await fakes.bounded(runtime.call_async("sleep", {"thread": "b", "milliseconds": 1}))
        return pages, sleeps_after_opens, read

    pages, sleeps_after_opens, read = asyncio.run(scenario())

    assert sleeps_after_opens == [3.0]
    assert [page.loaded for page in pages] == [["https://www.example.com/"], ["https://docs.example.com/"]]
    assert read == "42\n"
    assert time.sleeps == [3.0]


def test_an_action_on_a_page_waits_for_that_pages_site_and_not_on_a_local_page(tmp_path) -> None:
    time = FakeTime(gap=0.7, interval=3.0, sleep_advances=False)

    async def scenario():
        context = fakes.FakeContext()
        runtime = paced_runtime(tmp_path, time, context)
        public = register(runtime, context, "public")
        local = register(runtime, context, "local", "http://localhost:5173/")
        await fakes.bounded(runtime.call_async("open", {"thread": "public", "url": "https://example.com/"}))
        await fakes.bounded(runtime.call_async("scroll", {"thread": "local", "direction": "down"}))
        await fakes.bounded(runtime.call_async("scroll", {"thread": "local", "direction": "down"}))
        sleeps_before_public_scroll = list(time.sleeps)
        await fakes.bounded(runtime.call_async("scroll", {"thread": "public", "direction": "down"}))
        return public, local, sleeps_before_public_scroll

    public, local, sleeps_before_public_scroll = asyncio.run(scenario())

    assert sleeps_before_public_scroll == []
    assert (public.wheels, local.wheels) == (1, 2)
    # The later of the thread's 0.7 s gap and the site's slot 3 s after the load.
    assert time.sleeps == [3.0]


def test_a_call_whose_turn_is_too_far_away_fails_with_site_busy_and_loads_nothing(tmp_path) -> None:
    # Loads 2 s apart: twelve calls arriving at once would start at 0, 2, ..., 20 and 22 s.
    time = FakeTime(interval=2.0, sleep_advances=False)
    threads = [f"t{index}" for index in range(12)]

    async def scenario():
        context = fakes.FakeContext()
        runtime = paced_runtime(tmp_path, time, context)
        pages = [register(runtime, context, thread) for thread in threads]
        results = await fakes.bounded(
            asyncio.gather(
                *(runtime.call_async("open", {"thread": thread, "url": "https://example.com/"}) for thread in threads),
                return_exceptions=True,
            )
        )
        return pages, results

    pages, results = asyncio.run(scenario())

    failures = [result for result in results if isinstance(result, BaseException)]
    assert [getattr(failure, "code", failure) for failure in failures] == [ErrorCode.SITE_BUSY]
    assert sorted(len(page.loaded) for page in pages) == [0] + [1] * 11
    assert pages[results.index(failures[0])].loaded == []
    assert sorted(time.sleeps) == [2.0 * turn for turn in range(1, 11)]


class LaunchedContext(fakes.FakeContext, EventContext):
    def __init__(self) -> None:
        fakes.FakeContext.__init__(self)
        EventContext.__init__(self)

    on = EventContext.on


def test_the_runtime_counts_navigation_requests_of_the_browser_it_launched(tmp_path, monkeypatch) -> None:
    time = FakeTime(sleep_advances=False)
    context = None

    class FakeChromium:
        async def launch_persistent_context(self, **options):
            return context

    class FakeManager:
        async def __aenter__(self):
            return types.SimpleNamespace(chromium=FakeChromium())

        async def __aexit__(self, *exc):
            pass

    async def capture_default_args(chromium, **options):
        return []

    monkeypatch.setattr(bridge, "async_playwright", FakeManager)
    monkeypatch.setattr(bridge, "capture_default_args", capture_default_args)

    async def scenario():
        nonlocal context
        context = LaunchedContext()
        runtime = PatchrightRuntime(profile_dir=tmp_path / "profile", pacing=time.pacing())
        await fakes.bounded(runtime.call_async("new", {"thread": "a"}))
        sleeps_on_blank_page = list(time.sleeps)
        # A load no paced call started, such as a link the page followed by itself.
        context.emit("request", FakeRequest("https://example.com/next", navigation=True))
        register(runtime, context, "b")
        await fakes.bounded(runtime.call_async("open", {"thread": "b", "url": "https://example.com/"}))
        return sleeps_on_blank_page

    sleeps_on_blank_page = asyncio.run(scenario())

    assert sleeps_on_blank_page == []
    assert time.sleeps == [2.0]
