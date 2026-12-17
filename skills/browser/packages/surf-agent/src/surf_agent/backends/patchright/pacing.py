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
    """When each paced action and page load may start; one per bridge, shared by all its threads."""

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

    def attach(self, context: Any) -> None:
        # Context-level, so loads Surf did not start count too: a click's, a form's, a
        # redirect hop's, a popup's, an iframe's.
        context.on("request", self._on_request)

    @contextlib.asynccontextmanager
    async def action(self, thread: str, url: str, *, loads: bool) -> AsyncIterator[None]:
        """Holds thread's action on url, the page it acts on or loads, to the thread's gap.

        Only the gap: an action waits for no other thread, since most actions load nothing
        and one that does cannot be held back once it runs. A load also waits for its
        site's turn, in load(). One that could not get a turn fails here, before the call
        creates a window it would leave blank.
        """
        site = site_of(url)
        if site is None:
            yield
            return
        if loads:
            self._next_start(site)
        last_action = self._last_action.get(thread)
        if last_action is not None:
            wait = last_action + self._sample(*ACTION_GAP_S) - self._clock()
            if wait > 0:
                await self._sleep(wait)
        try:
            yield
        finally:
            now = self._clock()
            self._last_action[thread] = now
            self._expire(now)

    async def load(self, url: str) -> None:
        """Takes the next page load slot of url's site and waits for it; call right before loading url.

        Raises site_busy, taking nothing, when that slot is more than MAX_PACING_WAIT_S away.
        """
        site = site_of(url)
        if site is None:
            return
        start = self._next_start(site)
        # Taken before sleeping, so loads of one site queue a slot apart, in call order.
        self._next_load[site] = start + self._sample(*SITE_LOAD_INTERVAL_S)
        wait = start - self._clock()
        if wait > 0:
            await self._sleep(wait)

    def _next_start(self, site: str) -> float:
        """When site's next page load may start; raises site_busy if that is more than MAX_PACING_WAIT_S away."""
        now = self._clock()
        start = max(now, self._next_load.get(site, now))
        if start - now > MAX_PACING_WAIT_S:
            raise BridgeCodedError(
                ErrorCode.SITE_BUSY,
                f"{site} has page loads queued for more than {MAX_PACING_WAIT_S:g}s: Surf starts page loads "
                f"of one site {SITE_LOAD_INTERVAL_S[0]:g}-{SITE_LOAD_INTERVAL_S[1]:g}s apart across all "
                f"threads. Nothing was loaded; retry later, or load {site} from fewer threads at once.",
            )
        return start

    def _on_request(self, request: Any) -> None:
        if not request.is_navigation_request():
            return
        site = site_of(request.url)
        if site is None:
            return
        # The minimum interval, not a sampled one: a load Surf started has already taken
        # its sampled slot, which this must not stretch.
        now = self._clock()
        self._next_load[site] = max(self._next_load.get(site, now), now + SITE_LOAD_INTERVAL_S[0])

    def _expire(self, now: float) -> None:
        # Entries that can no longer delay anything go, so renaming or closing a thread
        # needs no pacing bookkeeping and the maps hold only recent activity.
        self._last_action = {thread: at for thread, at in self._last_action.items() if at + ACTION_GAP_S[1] > now}
        self._next_load = {site: at for site, at in self._next_load.items() if at > now}
