"""What a thread's page did that the agent would otherwise not see, and the questions it asks.

Each event becomes one line, kept on the thread whose page caused it until that thread's
next action reports it (issue #90). A question (``confirm()`` or ``prompt()``) on a page a
thread holds is held open instead, for the agent to answer (issue #97).

A question freezes more than its own page: a popup shares its opener's event loop when
they are same-site, so one asking freezes the other. So a question blocks every thread of
its family, the root thread and its popup threads.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import weakref
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from typing import Any

from patchright.async_api import Error as PlaywrightError

from ...errors import ErrorCode
from ..bridge_common import BridgeCodedError

# A page that opens dialogs in a loop gets each one answered at once, so it can queue
# lines faster than any action reports them.
MAX_REPORTED_EVENTS_PER_THREAD = 20
FIRST_ERROR_STATUS = 400
# The URL and status of the page's current document; about:blank has no navigation entry.
CURRENT_DOCUMENT_STATUS_SCRIPT = """() => {
  const [entry] = performance.getEntriesByType("navigation");
  return entry ? [entry.name, entry.responseStatus] : null;
}"""
# Short: the popup's adoption waits for it, and a page frozen in a script never answers.
FIRST_DOCUMENT_PROBE_TIMEOUT_S = 0.5
# Dialogs that ask the user to agree; either answer can be the destructive one.
QUESTION_DIALOG_TYPES = frozenset({"confirm", "prompt"})


@dataclass
class _ThreadLines:
    lines: list[str] = field(default_factory=list)
    omitted: int = 0


class PageEvents:
    def __init__(self, thread_of: Callable[[Any], str | None], root_of: Callable[[str], str]) -> None:
        # The thread holding a page now, or None for a page no thread holds yet.
        self._thread_of = thread_of
        # The root thread of a thread's family: itself, or the thread whose page opened its popup.
        self._root_of = root_of
        # Keyed by thread, not page, so lines outlive a page that closed or was replaced
        # before its thread's next action.
        self._lines: dict[str, _ThreadLines] = {}
        # Lines of a page no thread holds yet, such as a popup that alerts on load before
        # the bridge adopts it; adopt() hands them to the popup's thread. Weak, so a page
        # never adopted, like a tab a human opened, takes its lines with it.
        self._unowned: weakref.WeakKeyDictionary[Any, _ThreadLines] = weakref.WeakKeyDictionary()
        # Pages whose error page the response listener reported, so already past their first document.
        self._reported_error_pages: weakref.WeakSet[Any] = weakref.WeakSet()
        # The question each thread's page is frozen on, unanswered.
        self._questions: dict[str, Any] = {}
        # Per thread, the call waiting to hear that its family asked a question. At most one:
        # only a call holding the thread's lock watches.
        self._question_watchers: dict[str, asyncio.Future[None]] = {}

    def attach(self, context: Any) -> None:
        # Context-level, so a popup's dialog is answered even before the bridge adopts the
        # popup. Registering a dialog listener turns off Patchright's own answer: every
        # dialog must be answered here or by the agent, or its page stays frozen.
        context.on("dialog", self._on_dialog)
        context.on("dialogclosed", self._on_dialog_closed)
        context.on("response", self._on_response)

    def drain(self, thread: str, *, indent: str = "") -> str:
        """The lines recorded for thread since its last drain, one per event, each after indent."""
        recorded = self._lines.pop(thread, None)
        if recorded is None:
            return ""
        lines = list(recorded.lines)
        if recorded.omitted:
            lines.append(f"{recorded.omitted} more page events not shown")
        return "".join(f"{indent}{line}\n" for line in lines)

    def is_blocked(self, thread: str) -> bool:
        """Whether a question asked in thread's family waits for an answer."""
        return self._asking_thread(thread) is not None

    def question_error(self, thread: str, outcome: str) -> BridgeCodedError:
        """The dialog_open error for the question blocking thread; outcome says what became of the call."""
        asking = self._asking_thread(thread)
        assert asking is not None, "only a blocked thread has a question to report"
        dialog = self._questions[asking]
        whose = "the page" if asking == thread else f"the page of related thread {asking}, which can freeze this one too,"
        return BridgeCodedError(
            ErrorCode.DIALOG_OPEN,
            f"{whose} waits for an answer to {self._question_text(dialog)}: {self._how_to_answer(thread, asking)}. {outcome}",
        )

    @contextlib.contextmanager
    def watching_for_question(self, thread: str) -> Iterator[asyncio.Future[None]]:
        """A future done once a page of thread's family asks a question while the block runs."""
        asked: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._question_watchers[thread] = asked
        try:
            yield asked
        finally:
            del self._question_watchers[thread]

    async def answer(self, thread: str, *, accept: bool, prompt_text: str | None) -> tuple[Any, str]:
        """Answer the question thread's page asked; that page and the line saying how.

        Only the thread that asked answers: the answer's page events and lock are its own.
        """
        dialog = self._questions.get(thread)
        if dialog is None:
            asking = self._asking_thread(thread)
            if asking is None:
                raise RuntimeError("no dialog is waiting for an answer on this thread")
            raise RuntimeError(f"the dialog blocking this thread is on thread {asking}: {self._how_to_answer(thread, asking)}")
        if prompt_text is not None and not (accept and dialog.type == "prompt"):
            raise RuntimeError("prompt_text answers only an accepted prompt")
        del self._questions[thread]
        try:
            if accept:
                # Chrome answers a prompt with "" when no text is given, not with its default.
                chosen_text = dialog.default_value if prompt_text is None else prompt_text
                await dialog.accept(chosen_text)
            else:
                # Unlike accept(), Patchright's dismiss() ignores a dialog whose page closed
                # first, so a page closing as this is sent still reads as dismissed.
                await dialog.dismiss()
        except PlaywrightError as exc:
            raise BridgeCodedError(
                ErrorCode.OUTCOME_UNKNOWN,
                f"{self._question_text(dialog)} closed before Surf's answer reached it: its page closed, or a person answered it",
            ) from exc
        answered = f"answered {dialog.type} {self._quoted(dialog.message)}"
        if not accept:
            return dialog.page, f"{answered}: dismissed"
        if dialog.type == "prompt":
            return dialog.page, f"{answered}: accepted with {self._quoted(chosen_text)}"
        return dialog.page, f"{answered}: accepted"

    async def report_first_document(self, page: Any) -> None:
        """Report the error page a popup opened onto, which the response listener misses (issue #95).

        Patchright gives a popup a page only once its first navigation commits, so that
        navigation's response arrives with no page to name. The page itself still tells
        its current document's status, unless a later navigation, which the listener
        does see, replaced the document first.
        """
        try:
            async with asyncio.timeout(FIRST_DOCUMENT_PROBE_TIMEOUT_S):
                document = await page.evaluate(CURRENT_DOCUMENT_STATUS_SCRIPT)
        except (TimeoutError, PlaywrightError):
            # Frozen, navigating on or closed: the popup is adopted without its first status.
            return
        if document is None or page in self._reported_error_pages:
            return
        url, status = document
        if status >= FIRST_ERROR_STATUS:
            self._record(page, self._thread_of(page), self._navigation_line(url, status))

    def adopt(self, page: Any, thread: str) -> None:
        """Give thread the lines page recorded before any thread held it."""
        recorded = self._unowned.pop(page, None)
        if recorded is None:
            return
        adopted = self._lines.setdefault(thread, _ThreadLines())
        for line in recorded.lines:
            self._append(adopted, line)
        adopted.omitted += recorded.omitted

    def rename(self, thread: str, destination_thread: str) -> None:
        for by_thread in (self._lines, self._questions):
            by_thread.pop(destination_thread, None)
            if thread in by_thread:
                by_thread[destination_thread] = by_thread.pop(thread)

    def discard(self, thread: str) -> None:
        """Forget a closed thread's lines and question, so a new thread of that name starts clean."""
        self._lines.pop(thread, None)
        self._questions.pop(thread, None)

    async def _on_dialog(self, dialog: Any) -> None:
        # None before a popup's first navigation commits: answered, but not reported (#95).
        page = dialog.page
        thread = self._thread_of(page) if page is not None else None
        # A thread's page can ask only one question at a time: it is frozen until answered.
        if thread is not None and dialog.type in QUESTION_DIALOG_TYPES and thread not in self._questions:
            self._hold(thread, dialog)
            return
        # Patchright's own answer: dismiss, except leave the page when it asks before unloading.
        accept = dialog.type == "beforeunload"
        # Recorded before answering: the answer is what lets the action return, and the
        # action reports only the lines recorded by then.
        if page is not None:
            self._record(page, thread, f"{self._dialog_text(dialog)}: {'accepted' if accept else 'dismissed'}")
        try:
            if accept:
                await dialog.accept()
            else:
                await dialog.dismiss()
        except PlaywrightError:
            # Answering fails only once the dialog is gone: its page closed, or a human
            # answered it in the window first. Patchright's own answer ignores these too.
            pass

    def _hold(self, thread: str, dialog: Any) -> None:
        # Released by _on_dialog_closed however it closes, the page closing included.
        self._questions[thread] = dialog
        root = self._root_of(thread)
        for watching, watcher in self._question_watchers.items():
            if self._root_of(watching) == root and not watcher.done():
                watcher.set_result(None)

    def _how_to_answer(self, thread: str, asking: str) -> str:
        dialog = self._questions[asking]
        handle = "" if asking == thread else f'Thread("{asking}").'
        accepting = "accept=True, prompt_text=..." if dialog.type == "prompt" else "accept=True"
        return f"answer it with {handle}answer_dialog({accepting}) or {handle}answer_dialog(accept=False)"

    def _asking_thread(self, thread: str) -> str | None:
        """The thread whose question blocks thread: its own first, else one of its family's."""
        if thread in self._questions:
            return thread
        root = self._root_of(thread)
        return next((asking for asking in sorted(self._questions) if self._root_of(asking) == root), None)

    def _on_dialog_closed(self, dialog: Any) -> None:
        # Still held only when Surf did not answer it: a person did, in the window, or its
        # page closed. Patchright does not say which, and reports this before the page's close.
        thread = self._release(dialog)
        if thread is not None:
            self._record(dialog.page, thread, f"{self._dialog_text(dialog)}: answered in the window, or its page closed")

    def _release(self, dialog: Any) -> str | None:
        """Stop holding dialog; the thread that held it, or None when none did."""
        thread = next((name for name, held in self._questions.items() if held is dialog), None)
        if thread is not None:
            del self._questions[thread]
        return thread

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
        self._reported_error_pages.add(page)
        self._record(page, self._thread_of(page), self._navigation_line(response.url, response.status))

    def _navigation_line(self, url: str, status: int) -> str:
        return f"navigated to {url}: HTTP {status}"

    def _question_text(self, dialog: Any) -> str:
        text = f"{dialog.type} {self._quoted(dialog.message)}"
        if dialog.type == "prompt":
            text += f" (default {self._quoted(dialog.default_value)})"
        return text

    def _dialog_text(self, dialog: Any) -> str:
        return f"dialog {dialog.type} {self._quoted(dialog.message)}"

    def _quoted(self, text: str) -> str:
        # JSON quoting keeps a multi-line message on one line.
        return json.dumps(text, ensure_ascii=False)

    def _record(self, page: Any, thread: str | None, line: str) -> None:
        if thread is None:
            self._append(self._unowned.setdefault(page, _ThreadLines()), line)
        else:
            self._append(self._lines.setdefault(thread, _ThreadLines()), line)

    def _append(self, recorded: _ThreadLines, line: str) -> None:
        if len(recorded.lines) < MAX_REPORTED_EVENTS_PER_THREAD:
            recorded.lines.append(line)
        else:
            recorded.omitted += 1
