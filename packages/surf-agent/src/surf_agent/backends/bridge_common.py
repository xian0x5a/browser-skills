from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..errors import ErrorCode

STALE_REF_MESSAGE = "Ref {ref!r} not found in the current page snapshot. Capture a new snapshot."
CLOSED_TARGET_MESSAGE = "Target page, context or browser has been closed"
SNAPSHOT_DEPTH: int | None = None
SNAPSHOT_BOXES = False
# Playwright's aria-ref selector accepts AI snapshot refs from main frames and iframes.
NATIVE_ARIA_REF_PATTERN = re.compile(r"^(?:f\d+)?e\d+$")


class BridgeCodedError(RuntimeError):
    """Bridge failure whose category crosses the HTTP boundary as ``code``."""

    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code = code


# A failed action's page event lines travel beside its error, never inside its message:
# clients compare some messages exactly (CONTEXT_RESTART_REQUIRED).
_PAGE_EVENTS_ATTRIBUTE = "surf_page_events"


def attach_page_events(error: BaseException, page_events: str) -> None:
    if page_events:
        setattr(error, _PAGE_EVENTS_ATTRIBUTE, page_events)


def page_events_of(error: BaseException) -> str:
    return getattr(error, _PAGE_EVENTS_ATTRIBUTE, "")


@dataclass
class PageSlot:
    page: Any
    page_id: int
    # The CDP target of the thread's page, which Chrome names as the opener of the
    # page's popups. It holds for the page's life: Chrome does not prerender pages
    # Patchright controls (PrerenderingDisabledByDevTools), so no prerender activation
    # swaps it.
    target_id: str



def bridge_health_payload(backend: str, profile_dir: Path) -> dict[str, object]:
    """Affirm one normalized profile without exposing its machine-specific path."""
    normalized_profile = str(profile_dir.expanduser().resolve())
    return {
        "status": "ok",
        "backend": backend,
        "profile_identity": hashlib.sha256(normalized_profile.encode()).hexdigest(),
    }
