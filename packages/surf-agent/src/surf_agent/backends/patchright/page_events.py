"""What a thread's page did that the agent would otherwise not see: dialogs it opened and error pages it loaded.

Each event becomes one line, kept on the thread whose page caused it until that thread's
next action reports it (issue #90).
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from patchright.async_api import Error as PlaywrightError

# A page that opens dialogs in a loop gets each one answered at once, so it can queue
# lines faster than any action reports them.
MAX_REPORTED_EVENTS_PER_THREAD = 20
FIRST_ERROR_STATUS = 400
# Dialogs that ask the user to agree; dismissing one cancels what the page was about to do.
QUESTION_DIALOG_TYPES = frozenset({"confirm", "prompt"})


@dataclass(frozen=True)
class DialogAcceptance:
    """Accept dialogs; a prompt gets ``prompt_text``, or its default value when None."""

    prompt_text: str | None = None


@dataclass
class _ThreadLines:
    lines: list[str] = field(default_factory=list)
    omitted: int = 0


class PageEvents:
    def __init__(self, thread_of: Callable[[Any], str | None]) -> None:
        # The thread holding a page now, or None for a page no thread holds yet, such as a
        # popup the bridge has not adopted: its dialogs are answered but not reported.
        self._thread_of = thread_of
        # Keyed by thread, not page, so lines outlive a page that closed or was replaced
        # before its thread's next action.
        self._lines: dict[str, _ThreadLines] = {}
        self._acceptance: dict[str, DialogAcceptance] = {}

    def attach(self, context: Any) -> None:
        # Context-level, so a popup's dialog is answered even before the bridge adopts the
        # popup. Registering a dialog listener turns off Patchright's own answer: every
        # dialog must be answered here, or its page stays frozen.
        context.on("dialog", self._on_dialog)
        context.on("response", self._on_response)

    @contextlib.contextmanager
    def accepting(self, thread: str, acceptance: DialogAcceptance | None) -> Iterator[None]:
        """Accept the dialogs thread's page opens while the block runs, when acceptance is given."""
        if acceptance is None:
            yield
            return
        self._acceptance[thread] = acceptance
        try:
            yield
        finally:
            del self._acceptance[thread]

    def drain(self, thread: str) -> str:
        """The lines recorded for thread since its last drain, one per event."""
        recorded = self._lines.pop(thread, None)
        if recorded is None:
            return ""
        lines = list(recorded.lines)
        if recorded.omitted:
            lines.append(f"{recorded.omitted} more page events not shown")
        return "".join(f"{line}\n" for line in lines)

    def rename(self, thread: str, destination_thread: str) -> None:
        if thread in self._lines:
            self._lines[destination_thread] = self._lines.pop(thread)

    def discard(self, thread: str) -> None:
        """Forget a closed thread's lines, so a new thread of that name starts clean."""
        self._lines.pop(thread, None)

    async def _on_dialog(self, dialog: Any) -> None:
        page = dialog.page
        thread = self._thread_of(page) if page is not None else None
        acceptance = self._acceptance.get(thread) if thread is not None else None
        # Patchright's own answer: dismiss, except leave the page when it asks before unloading.
        accept = acceptance is not None or dialog.type == "beforeunload"
        # Recorded before answering: the answer is what lets the action return, and the
        # action reports only the lines recorded by then.
        if thread is not None:
            self._record(thread, self._dialog_line(dialog, accepted=accept))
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
        thread = self._thread_of(page)
        if thread is None or frame.parent_frame is not None:
            return
        self._record(thread, f"navigated to {response.url}: HTTP {response.status}")

    def _dialog_line(self, dialog: Any, *, accepted: bool) -> str:
        # JSON quoting keeps a multi-line message on one line.
        message = json.dumps(dialog.message, ensure_ascii=False)
        line = f"dialog {dialog.type} {message}: {'accepted' if accepted else 'dismissed'}"
        if not accepted and dialog.type in QUESTION_DIALOG_TYPES:
            line += "; to accept, repeat the action inside `with thread.accept_dialogs():`"
        return line

    def _record(self, thread: str, line: str) -> None:
        recorded = self._lines.setdefault(thread, _ThreadLines())
        if len(recorded.lines) < MAX_REPORTED_EVENTS_PER_THREAD:
            recorded.lines.append(line)
        else:
            recorded.omitted += 1
