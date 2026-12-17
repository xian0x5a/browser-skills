"""Importable browser interaction handles for Surf."""

from __future__ import annotations

import math
import os
import sys
from collections.abc import Callable, Sequence
from itertools import count
from pathlib import Path
from typing import Any, TextIO

from .backends.base import ScreenshotOptions, WaitConditions
from .runtime import SurfAgent, safe_thread_name
from .snapshots import SnapshotCapture, choose_snapshot_diff
from .constants import DEFAULT_THREAD, POPUP_THREAD_SEPARATOR
from .errors import BridgeToolError, SurfAgentError


Snapshot = SnapshotCapture
_observation_ids = count(1)
# Keyed by thread name, not handle: the agent reads one stdout per process, and
# models rebuild Thread(name) in every session cell, which would otherwise drop
# the baseline and print the full page each time.
_baselines: dict[str, tuple[int, Snapshot]] = {}


def _create_agent(name: str) -> SurfAgent:
    """Construct the existing lifecycle-owning agent at the private test seam."""
    return SurfAgent(thread=name)


class Thread:
    """A named, agent-owned browser interaction context.

    A thread maps to Surf's currently dedicated browser window. It is not a
    tab selector. Handles for the same name in one process share its emission
    baseline.
    """

    def __init__(self, name: str = DEFAULT_THREAD) -> None:
        self.name = safe_thread_name(name)
        self._agent = _create_agent(self.name)

    def open(self, url: str, *, timeout_ms: int | None = None) -> str:
        """Navigate this thread's page to *url* and return backend output.

        ``timeout_ms`` bounds the wait for the page to load; None selects the backend default.
        """
        if timeout_ms is not None:
            if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int):
                raise TypeError("open timeout_ms must be an int")
            if timeout_ms <= 0:
                raise ValueError("open timeout_ms must be positive")
        _baselines.pop(self.name, None)
        return self._reported(lambda: self._agent.browser_backend.open(url, timeout_ms))

    def is_open(self) -> bool:
        """Return managed-open state without starting a backend.

        Backends verify remembered ownership against a running bridge.
        Neither path creates a missing browser window.
        """
        return self._agent.browser_backend.is_open()

    def click(self, target: str) -> str:
        return self._reported(lambda: self._agent.browser_backend.click(target))

    def click_at(self, x: float, y: float) -> str:
        """Click viewport point (x, y) in CSS pixels, the coordinates ``screenshot()`` images use.

        Reaches page content no ref or selector can, such as a closed shadow root.
        """
        for label, value in (("x", x), ("y", y)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise TypeError(f"click_at {label} must be a number")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"click_at {label} must be a finite, nonnegative number")
        return self._reported(lambda: self._agent.browser_backend.click_at(x, y))

    def fill(self, target: str, text: str) -> str:
        return self._reported(lambda: self._agent.browser_backend.fill(target, text))

    def upload(self, target: str, paths: str | os.PathLike[str] | Sequence[str | os.PathLike[str]]) -> str:
        """Set the files of an ``<input type=file>``; an empty sequence clears it."""
        if isinstance(paths, (str, os.PathLike)):
            paths = [paths]
        # The bridge runs in another process with its own working directory,
        # so resolve against the caller's and fail here on a missing file.
        resolved = [Path(path).resolve(strict=True) for path in paths]
        return self._reported(lambda: self._agent.browser_backend.upload(target, [str(path) for path in resolved]))

    def type_text(self, text: str) -> str:
        return self._reported(lambda: self._agent.browser_backend.type_text(text))

    def press(self, key: str) -> str:
        return self._reported(lambda: self._agent.browser_backend.press(key))

    def scroll(self, direction: str) -> str:
        return self._reported(lambda: self._agent.browser_backend.scroll(direction))

    def sleep(self, milliseconds: int) -> str:
        """Pause for a fixed time; prefer ``wait()`` on a page condition."""
        if isinstance(milliseconds, bool) or not isinstance(milliseconds, int):
            raise TypeError("sleep milliseconds must be an int")
        if milliseconds < 0:
            raise ValueError("sleep milliseconds must not be negative")
        return self._reported(lambda: self._agent.browser_backend.sleep_ms(milliseconds))

    def wait(
        self,
        text: str | None = None,
        *,
        gone: str | None = None,
        url: str | None = None,
        timeout_ms: int | None = None,
    ) -> str:
        """Wait until every given page condition holds.

        ``text`` must become visible, ``gone`` text must stop being visible,
        and ``url`` is a glob over the full page URL. Unmet conditions raise
        ``SurfAgentError`` with code ``wait_timeout`` naming the page state.
        """
        if isinstance(text, int):
            raise TypeError("wait takes page conditions; use sleep(milliseconds) for a fixed pause")
        conditions = {"text": text, "gone": gone, "url": url}
        for label, value in conditions.items():
            if value is not None and (not isinstance(value, str) or not value):
                raise ValueError(f"wait {label} condition must be a nonempty string")
        if all(value is None for value in conditions.values()):
            raise ValueError("wait needs at least one of text, gone= or url=")
        if timeout_ms is not None:
            if isinstance(timeout_ms, bool) or not isinstance(timeout_ms, int):
                raise TypeError("wait timeout_ms must be an int")
            if timeout_ms <= 0:
                raise ValueError("wait timeout_ms must be positive")
        return self._reported(
            lambda: self._agent.browser_backend.wait_for(WaitConditions(text=text, gone=gone, url=url, timeout_ms=timeout_ms))
        )

    def back(self) -> str:
        _baselines.pop(self.name, None)
        return self._reported(lambda: self._agent.browser_backend.back())

    def answer_dialog(self, accept: bool, *, prompt_text: str | None = None) -> str:
        """Answer the confirm or prompt this thread's page waits on, as named by its ``dialog_open`` error.

        The page continues from the question with this answer. An accepted prompt gets
        ``prompt_text``, or its own default value when None.
        """
        if not isinstance(accept, bool):
            raise TypeError("answer_dialog accept must be a bool")
        if prompt_text is not None and not isinstance(prompt_text, str):
            raise TypeError("answer_dialog prompt_text must be a string")
        return self._reported(lambda: self._agent.browser_backend.answer_dialog(accept, prompt_text))

    def _reported(self, action: Callable[[], str]) -> str:
        """Run an action, print what its page did, and return the action's output.

        Action output is one status line, then a line for each thing the page did that the
        agent would otherwise not see: a popup it opened, an alert Surf dismissed, an error
        page it loaded. A failed action carries those lines beside its error. Printed, not
        only returned, because scripts rarely print action output, and an error page means
        the action did not do what it was for.
        """
        try:
            output = action()
        except BridgeToolError as error:
            self._print_page_events(error.page_events)
            raise
        self._print_page_events(output.partition("\n")[2])
        return output

    def _print_page_events(self, page_events: str) -> None:
        # Only \n ends a line: a dialog message can hold U+2028, which splitlines() splits on.
        for line in page_events.rstrip("\n").split("\n") if page_events else []:
            print(f'Thread("{self.name}"): {line}', file=sys.stderr)

    def text(self, target: str | None = None) -> str:
        """Visible text of the page, or of one region chosen by snapshot ref or CSS selector."""
        if target is not None and (not isinstance(target, str) or not target):
            raise ValueError("text target must be a nonempty ref or selector")
        return self._agent.browser_backend.text(target)

    def screenshot(self, path: str, *, full_page: bool = False) -> str:
        return self._agent.browser_backend.screenshot(ScreenshotOptions(path=path, full_page=full_page))

    def evaluate(self, code: str) -> Any:
        return self._agent.browser_backend.evaluate_value(code)

    def responses(self) -> list[dict[str, Any]]:
        """API responses this page received since the last ``open()``, oldest first.

        Each entry has ``key``, ``method``, ``status``, ``url``, ``content_type``,
        ``size``, and ``shape`` (a structure preview) or ``body_omitted``.
        """
        return self._agent.browser_backend.responses()

    def response_body(self, key: str) -> Any:
        """Full body of one captured response: parsed JSON, or text."""
        detail = self._agent.browser_backend.response_body(key)
        if detail.get("body_omitted"):
            raise SurfAgentError(f"response {key} body was not kept: {detail['body_omitted']}")
        return detail["body"]

    def snapshot(self) -> Snapshot:
        """Capture a complete snapshot value without changing emission state."""
        return self._capture()

    def emit(self, snapshot: Snapshot, *, full: bool = False, sink: TextIO | None = None) -> None:
        """Emit a numbered observation and advance baseline after a complete write.

        Automatic emission compares against the last successfully emitted
        snapshot. Before a baseline exists it emits the complete value.
        """
        if not isinstance(snapshot, SnapshotCapture):
            raise TypeError("emit expects a snapshot returned by snapshot()")
        # Reserve before writing: partial output must never reuse an observation ID.
        observation_id = next(_observation_ids)
        baseline = _baselines.get(self.name)
        if full or baseline is None:
            output = snapshot.text
        else:
            baseline_id, baseline_snapshot = baseline
            output = choose_snapshot_diff(
                baseline_snapshot,
                snapshot,
                before_label=f"observation {baseline_id}",
                after_label=f"observation {observation_id}",
            ).output
        # Include an empty body line too; preserve the immutable snapshot value.
        if not output.endswith("\n"):
            output += "\n"
        frame = (
            f"--- BEGIN observation {observation_id} ---\n"
            f"{output}"
            f"--- END observation {observation_id} ---\n"
        )
        destination = sys.stdout if sink is None else sink
        if destination.write(frame) != len(frame):
            raise SurfAgentError("observation output was not completely written")
        _baselines[self.name] = observation_id, snapshot

    def close(self) -> None:
        """Close this thread's managed browser page."""
        status = self._agent.browser_backend.close()
        if status not in (None, 0):
            raise SurfAgentError(f"close failed for thread {self.name}: backend returned status {status}")
        _baselines.pop(self.name, None)

    def popups(self) -> list[Thread]:
        """The open popup threads of this thread, or of the thread a popup thread belongs to, in opening order."""
        root = self.name.partition(POPUP_THREAD_SEPARATOR)[0]
        prefix = root + POPUP_THREAD_SEPARATOR
        names = [row["thread"] for row in self._agent.browser_backend.list_threads() if row["thread"].startswith(prefix)]
        return [Thread(name) for name in sorted(names, key=lambda name: int(name.removeprefix(prefix)))]

    def focus(self) -> None:
        """Bring the managed window to the foreground."""
        status = self._agent.browser_backend.focus()
        if status not in (None, 0):
            raise SurfAgentError(f"focus failed for thread {self.name}")

    def _capture(self) -> Snapshot:
        capture = self._agent.browser_backend.capture_snapshot()
        if not isinstance(capture, SnapshotCapture):
            raise TypeError("browser backend returned an invalid snapshot capture")
        return capture


__all__ = ["Snapshot", "Thread"]
