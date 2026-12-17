"""Paces actions so Surf never loads one site in bursts (docs/adr/0016-pace-page-loads-per-site.md)."""

from __future__ import annotations

import asyncio
import contextlib
import random
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from ...config import PUBLIC_SUFFIX_LIST, ascii_host
from ...constants import MAX_PACING_WAIT_S
from ...errors import ErrorCode
from ..bridge_common import BridgeCodedError

# A person pauses between actions; sampled per action, so the rhythm is not mechanical.
ACTION_GAP_S = (0.4, 1.0)
# Page loads of one site, by any thread, start this far apart: at most about 20 a minute.
# Frequent loads of one site made Cloudflare answer 520, and about 60 Google searches
# within minutes brought a captcha.
SITE_LOAD_INTERVAL_S = (2.0, 4.0)


def site_of(url: str) -> str | None:
    """url's site as the browser sees it, its registrable domain; None for pages Surf does not pace.

    Private suffixes count, so a.github.io and b.github.io are two sites. IP addresses,
    localhost and names under no public suffix (.test, .local) have no registrable domain:
    local servers, which pacing would only slow down.
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        # Such a URL loads nothing, so there is nothing to pace.
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    # ASCII, so a site typed in Unicode and the punycode Chrome reports are one site.
    extracted = PUBLIC_SUFFIX_LIST(ascii_host(parts.hostname), include_psl_private_domains=True)
    return extracted.top_domain_under_public_suffix or None


class Pacing:
    """When each paced action may start; one per bridge, shared by all its threads."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        sample: Callable[[float, float], float] = random.uniform,
        sleep: Callable[[float], Awaitable[Any]] = asyncio.sleep,
    ) -> None:
        self._clock = clock
        self._sample = sample
        self._sleep = sleep
        # Per thread: when its last paced action on a public site ended.
        self._last_action: dict[str, float] = {}
        # Per site: when its next page load may start.
        self._next_load: dict[str, float] = {}
        # Per thread with a paced action in flight: when its waits must be over, so no
        # call waits longer than the client allows for (MAX_PACING_WAIT_S). A thread runs
        # one call at a time, so this is the action's own.
        self._deadlines: dict[str, float] = {}

    def attach(self, context: Any) -> None:
        # Context-level, so loads no paced call started count too: a click, a form, a
        # redirect hop, a popup, an iframe.
        context.on("request", self._on_request)

    @contextlib.asynccontextmanager
    async def action(self, thread: str, url: str, *, loads: bool) -> AsyncIterator[None]:
        """Paces thread's action on url: the page it acts on or, for a load, the page it loads.

        On a public site the action starts after the thread's gap. One that loads no page
        also waits until the site may load again, since it may load one; a load waits for
        the site's turn in load(), right before it starts. Raises site_busy, taking
        nothing, once the action could not start within MAX_PACING_WAIT_S.
        """
        site = site_of(url)
        if site is None:
            yield
            return
        deadline = self._clock() + MAX_PACING_WAIT_S
        self._deadlines[thread] = deadline
        try:
            if loads:
                # Before the call creates a window it could not load anything into.
                self._require_turn_by(site, deadline)
            await self._wait_for_gap(thread)
            if not loads:
                await self._wait_for_site(site, deadline, takes_slot=False)
        except BaseException:
            del self._deadlines[thread]
            raise
        try:
            yield
        finally:
            del self._deadlines[thread]
            now = self._clock()
            self._last_action[thread] = now
            self._expire(now)

    async def load(self, thread: str, url: str) -> None:
        """Waits until url's site may load, right before thread starts loading url, and takes its slot."""
        site = site_of(url)
        if site is None:
            return
        deadline = self._deadlines.get(thread, self._clock() + MAX_PACING_WAIT_S)
        await self._wait_for_site(site, deadline, takes_slot=True)

    async def _wait_for_gap(self, thread: str) -> None:
        last_action = self._last_action.get(thread)
        if last_action is None:
            return
        wait = last_action + self._sample(*ACTION_GAP_S) - self._clock()
        if wait > 0:
            await self._sleep(wait)

    async def _wait_for_site(self, site: str, deadline: float, *, takes_slot: bool) -> None:
        while True:
            start = self._require_turn_by(site, deadline)
            now = self._clock()
            if takes_slot:
                # Taken before sleeping, so loads of one site queue a slot apart.
                self._next_load[site] = start + self._sample(*SITE_LOAD_INTERVAL_S)
            if start <= now:
                return
            await self._sleep(start - now)
            if takes_slot:
                return
            # Not holding a slot, it looks again: a load may have taken the site's turn
            # while it slept.

    def _require_turn_by(self, site: str, deadline: float) -> float:
        """When site may load next; raises site_busy if that is past deadline."""
        now = self._clock()
        start = max(now, self._next_load.get(site, now))
        if start > deadline:
            raise BridgeCodedError(
                ErrorCode.SITE_BUSY,
                f"{site} may load its next page in {start - now:.1f}s, past the {MAX_PACING_WAIT_S:g}s "
                f"a call waits for its turn: Surf spaces page loads of one site {SITE_LOAD_INTERVAL_S[0]:g}-"
                f"{SITE_LOAD_INTERVAL_S[1]:g}s apart across all threads. The call stopped before acting "
                f"on the page; retry later, or load {site} from fewer threads at once.",
            )
        return start

    def _on_request(self, request: Any) -> None:
        if not request.is_navigation_request():
            return
        site = site_of(request.url)
        if site is None:
            return
        # The minimum interval, not a sampled one: a load a paced call started has already
        # taken its sampled slot, which this must not stretch.
        now = self._clock()
        self._next_load[site] = max(self._next_load.get(site, now), now + SITE_LOAD_INTERVAL_S[0])

    def _expire(self, now: float) -> None:
        # Entries that can no longer delay anything go, so renaming or closing a thread
        # needs no pacing bookkeeping and the maps hold only recent activity.
        self._last_action = {thread: at for thread, at in self._last_action.items() if at + ACTION_GAP_S[1] > now}
        self._next_load = {site: at for site, at in self._next_load.items() if at > now}
