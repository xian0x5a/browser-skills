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
        # Per thread: when its last paced action ended.
        self._last_action: dict[str, float] = {}
        # Per site: when its next page load may start.
        self._next_load: dict[str, float] = {}

    def attach(self, context: Any) -> None:
        # Context-level, so loads no paced call started count too: a click, a form, a
        # redirect hop, a popup, an iframe.
        context.on("request", self._on_request)

    @contextlib.asynccontextmanager
    async def turn(self, thread: str, url: str, *, loads: bool) -> AsyncIterator[None]:
        """Waits for thread's action on url to start, then holds the turn while it runs.

        A paced action on a public site starts after the thread's gap and once the site
        may load again; one that loads a page also takes the site's next load slot. Raises
        site_busy, having waited for nothing and taken nothing, when the start is more
        than MAX_PACING_WAIT_S away.
        """
        await self._wait(thread, url, loads=loads)
        try:
            yield
        finally:
            now = self._clock()
            self._last_action[thread] = now
            self._expire(now)

    async def _wait(self, thread: str, url: str, *, loads: bool) -> None:
        site = site_of(url)
        if site is None:
            return
        now = self._clock()
        start = max(now, self._next_load.get(site, now))
        last_action = self._last_action.get(thread)
        if last_action is not None:
            start = max(start, last_action + self._sample(*ACTION_GAP_S))
        if start - now > MAX_PACING_WAIT_S:
            raise BridgeCodedError(
                ErrorCode.SITE_BUSY,
                f"{site} may load its next page in {start - now:.0f}s, past the {MAX_PACING_WAIT_S:g}s "
                f"a call waits: Surf spaces page loads of one site {SITE_LOAD_INTERVAL_S[0]:g}-"
                f"{SITE_LOAD_INTERVAL_S[1]:g}s apart across all threads. Nothing ran; retry later, "
                f"or load {site} from fewer threads at once.",
            )
        if loads:
            # Taken before sleeping, so threads waiting for one site queue a slot apart.
            self._next_load[site] = start + self._sample(*SITE_LOAD_INTERVAL_S)
        if start > now:
            await self._sleep(start - now)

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
