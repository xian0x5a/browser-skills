"""What a page did that the agent would otherwise not see: dialogs it opened and error pages it loaded.

Each event becomes one line, kept on the page that caused it until the next action on
that page's thread reports it (issue #90).
"""

from __future__ import annotations

import json
import weakref
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from patchright.async_api import Error as PlaywrightError

# A page that opens dialogs in a loop gets each one answered at once, so it can queue
# lines faster than any action reports them.
MAX_REPORTED_EVENTS_PER_PAGE = 20
FIRST_ERROR_STATUS = 400
# Dialogs that ask the user to agree; dismissing one cancels what the page was about to do.
QUESTION_DIALOG_TYPES = frozenset({"confirm", "prompt"})


@dataclass(frozen=True)
class DialogAcceptance:
    """Accept dialogs; a prompt gets ``prompt_text``, or its default value when None."""

    prompt_text: str | None = None


@dataclass
class _PageLines:
    lines: list[str] = field(default_factory=list)
    omitted: int = 0


class PageEvents:
    def __init__(self, acceptance_for: Callable[[Any], DialogAcceptance | None]) -> None:
        # Called with the dialog's page; None answers as Patchright does with no listener.
        self._acceptance_for = acceptance_for
        # Weak, so lines leave with their page, but only once nothing holds it: an action
        # holds its page until it has reported the lines of a page that closed during it.
        self._pages: weakref.WeakKeyDictionary[Any, _PageLines] = weakref.WeakKeyDictionary()

    def attach(self, context: Any) -> None:
        # Context-level, so a popup's dialog is answered even before the bridge adopts the
        # popup. Registering a dialog listener turns off Patchright's own answer: every
        # dialog must be answered here, or its page stays frozen.
        context.on("dialog", self._on_dialog)
        context.on("response", self._on_response)

    def drain(self, *pages: Any) -> str:
        """The lines recorded for each distinct page given since its last drain, one per event."""
        lines: list[str] = []
        for page in dict.fromkeys(page for page in pages if page is not None):
            recorded = self._pages.pop(page, None)
            if recorded is None:
                continue
            lines.extend(recorded.lines)
            if recorded.omitted:
                lines.append(f"{recorded.omitted} more page events not shown")
        return "".join(f"{line}\n" for line in lines)

    async def _on_dialog(self, dialog: Any) -> None:
        page = dialog.page
        acceptance = self._acceptance_for(page) if page is not None else None
        # Patchright's own answer: dismiss, except leave the page when it asks before unloading.
        accept = acceptance is not None or dialog.type == "beforeunload"
        # Recorded before answering: the answer is what lets the action return, and the
        # action reports only the lines recorded by then.
        if page is not None:
            self._record(page, self._dialog_line(dialog, accepted=accept))
        try:
            if accept:
                # Chrome answers a prompt with "" when no text is given, not with its default.
                chosen_text = acceptance.prompt_text if acceptance is not None else None
                await dialog.accept(dialog.default_value if chosen_text is None else chosen_text)
            else:
                await dialog.dismiss()
        except PlaywrightError:
            # Answering fails only once the dialog is gone: its page closed, or a human
            # answered it in the window first. Patchright's own answer ignores these too.
            pass

    def _on_response(self, response: Any) -> None:
        if response.status < FIRST_ERROR_STATUS:
            return
        request = response.request
        if not request.is_navigation_request():
            return
        try:
            frame = request.frame
            page = frame.page
        except PlaywrightError:
            # Responses of not-yet-initialized pages arrive without a page. A listener
            # exception would resurface on the next unrelated Patchright call.
            return
        if frame.parent_frame is not None:
            return
        self._record(page, f"navigated to {response.url}: HTTP {response.status}")

    def _dialog_line(self, dialog: Any, *, accepted: bool) -> str:
        # JSON quoting keeps a multi-line message on one line.
        message = json.dumps(dialog.message, ensure_ascii=False)
        line = f"dialog {dialog.type} {message}: {'accepted' if accepted else 'dismissed'}"
        if not accepted and dialog.type in QUESTION_DIALOG_TYPES:
            line += "; to accept, repeat the action inside `with thread.accept_dialogs():`"
        return line

    def _record(self, page: Any, line: str) -> None:
        recorded = self._pages.setdefault(page, _PageLines())
        if len(recorded.lines) < MAX_REPORTED_EVENTS_PER_PAGE:
            recorded.lines.append(line)
        else:
            recorded.omitted += 1
