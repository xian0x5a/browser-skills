---
status: done
---

## Goal

Issue #97: when a page asks a question (`confirm()` or `prompt()`), Surf holds the dialog open, stops the agent's cell with a `dialog_open` error, and lets the agent answer it with `thread.answer_dialog(accept=...)`. The page then resumes where `confirm()` left off, so the action runs once and the answer is the one the agent chose after reading the question.

## Intention

PR #96 (merged) answers every dialog itself by dismissing it and only reports the answer. That is wrong when Cancel is the destructive answer (`if (confirm("Save before closing?")) save(); closeEditor();`), and redoing the action inside `accept_dialogs()` also accepts chained confirms the agent never read. The user chose to interrupt the cell, then chose option A (answer the held dialog) over B (dismiss, then redo) after advice from Gemini Carbon (for B) and Claude Fable (for A); see Decisions.

## Scope & Constraints

- Only `confirm` and `prompt` on a page a thread holds are held. `alert`, `beforeunload`, and any dialog on a page no thread holds yet keep #96's behavior: answered at once (dismiss; accept `beforeunload`) and reported as a page event line.
- Error pages stay report-only.
- Remove `thread.accept_dialogs()` and its plumbing (superseded; user rule: remove superseded code, no compatibility path). Scripts that expect a known question answer it in code by catching `dialog_open`.
- ADR 0014 replaces ADR 0013 (delete 0013; list its approach under Considered Options).
- Live checks use local pages only (never Google; see AGENTS.md). Headed checks run under `xvfb-run`, never on the user's display.
- Pin `skills/browser/runtime-revision` in the commit after the last `packages/` commit, push both together.

## Design

Code lives in `packages/surf-agent/src/surf_agent/backends/patchright/page_events.py` (dialog answering, holding, page event lines) and `bridge.py` (calls, locks, popups).

1. **Hold.** The context `dialog` listener holds a `confirm`/`prompt` whose page a thread holds: it stores the dialog as that thread's held dialog and wakes any call of that thread waiting on "a question was held". It answers nothing.
2. **Interrupt.** Every thread-locked call (actions, `wait`, `sleep`, and reads such as `snapshot`, `text`, `eval`, `screenshot`) races its work against "a question was held on this thread". If the question wins, the call raises `BridgeCodedError(DIALOG_OPEN, ...)` at once with the dialog's type, message and, for a prompt, its default value, plus the page event lines recorded so far (beside the error). The interrupted work is cancelled (revised after review, see Decisions): no step of Surf's own runs after the error; input Patchright already sent still reaches the page once answered, so the error tells the agent to check the page before repeating the call.
3. **Fail fast.** While a thread has a held dialog, every thread-locked call except `answer-dialog`, `close` and `focus` raises `dialog_open` before touching the page, checked after a closed popup thread's `page_closed` (`close` and `focus` are never interrupted either) (the page is frozen: `evaluate`, `screenshot` and `aria_snapshot` hang; `title()` returns `''` at once). `list` and `state` keep working.
4. **Answer.** `answer-dialog` (args `accept: bool`, `prompt_text: str | None`) is an action command: it answers the held dialog (a prompt gets `prompt_text`, or its default value when None, since Chrome answers `""` otherwise), then waits until the page responds again: `page.evaluate` returns once the resumed handler finishes, or fails with "Execution context was destroyed" when the handler navigated, after which it waits for `domcontentloaded`; a page that closed itself counts as settled. The generic race from step 2 turns a chained question into `dialog_open` again. Output: `answered <type> "<message>": accepted|dismissed`, then page event lines and popup announcements as for any action. No held dialog: raise a plain error saying so (a person may have answered it in the window).
5. **Release.** A held dialog is cleared when: the agent answers it; context `dialogclosed` fires for a dialog Surf did not answer, which covers a person answering it in the window and its page closing (record `dialog <type> "<message>": answered in the window, or its page closed`); the thread is closed (`close`, `close-matching` discard it; Fable verified `page.close()` works while held); the bridge stops. `rename-thread` moves it with the thread. If Surf's answer fails because the dialog is already gone, raise `outcome_unknown`.
7. **Family scope.** A question blocks every thread of its family (the root thread and its popup threads), not only its own: fail fast and the race apply family-wide, but only the thread that asked answers it (revised after review: answering from another thread drained the wrong thread's events and ran under the wrong lock). The `dialog_open` error names the asking thread's handle, such as `Thread("shop/1")`.
6. **Client.** `ErrorCode.DIALOG_OPEN = "dialog_open"`; `Thread.answer_dialog(accept: bool, *, prompt_text: str | None = None) -> str` (action output, printed page events like other actions); remove `accept_dialogs`, `accepting_dialogs`, `_PerThreadArgs` and the bridge's acceptance.

## Work Plan

1. Bridge and client: steps 1-4 and 6. Verify with a runtime probe (`/tmp` script driving `PatchrightRuntime`): confirm held, click raises `dialog_open` within ~100 ms, other calls fail fast, answer accepts and the page saw true, chained confirm raises again, navigation after answer reports its 404, prompt default and text.
2. Release paths (step 5). Verify page close, thread close, rename, stop. Verify the person-answers path headed under `xvfb-run` with `xdotool key Return`.
3. Docs: `skills/browser/SKILL.md` dialog paragraph, `skills/browser/docs/python-api.md` (`answer_dialog` section, `dialog_open` in Errors, action output lines, drop `accept_dialogs`), ADR 0014 replacing 0013, glossary check.
4. Tests by an independent agent (live: `tests/test_patchright_page_events.py`; unit: `tests/test_thread.py`), replacing the `accept_dialogs` tests.
5. Independent review (Gemini Carbon); fix real findings.
6. Pin runtime, push, open PR (`Closes #97`).

## Validation

- `cd packages/surf-agent && uv run pytest -q` (non-live) passes.
- `SURF_TEST_LIVE_PATCHRIGHT=1 uv run pytest -q tests/test_patchright_page_events.py tests/test_thread.py tests/test_patchright_close_matching.py` and the popup/primitives live files pass.
- Headed person-answers check under `xvfb-run` recorded in Progress.

## Progress

- 2026-12-06: Issue #97 opened; branch `feat/hold-question-dialogs` from `main` at f7f31f0 (#96 merged). Probes done (see Surprises).
- 2026-12-06: Step 1 done (bridge and client), commit 1351dc7. Runtime probe (`/tmp/probe97/runtime_probe.py`, headless, local pages): click raises `dialog_open` in 25-46 ms; `snapshot` fails fast; `focus`, `list` and `state` work while held; accept, dismiss, prompt default and text reach the page; a chained confirm raises again from `answer-dialog`; the 404 after an answer is reported in its output; a `setTimeout` confirm interrupts the next `sleep`; an on-load confirm interrupts `open`; `close` releases the question. Tests of the removed `accept_dialogs` behavior deleted; replacements come in step 4.
- 2026-12-06: Step 2 done (release paths, plus design step 7 after a surprise). Release probe (`/tmp/probe97/release_probe.py`): rename moves the question; a popup's question makes the root fail fast and the root's `answer-dialog` answers it; a popup page closed outside Surf releases it; stop clears it. Headed under `xvfb-run` (Wayland unset), `xdotool key Return` on the held confirm released it and the next action reported `dialog confirm "Delete?": answered in the window`. Live page-event, popup and close-matching suites: 60 passed.
- 2026-12-06: Step 3 done (docs). SKILL.md dialog paragraph and API line, python-api.md `answer_dialog` section (one paragraph: SKILL.md teaches `grep -A3` on method headings), action output lines, `dialog_open` in Errors; ADR 0013 rewritten as ADR 0014 (`git mv`); glossary gains **Question**. `tests/test_surf_api_docs.py` had been failing on `main` since #96 (its `accept_dialogs` section had a code block after the paragraph); it passes now. Root `tests/`: 46 passed, 1 skipped.
- 2026-12-06: Fix 9c68d42: a popup that closes itself after the answer made `answer-dialog` from the opener raise `page_closed`; settling now counts a closed page as settled.
- 2026-12-06: Step 4 done (tests by an independent Sonnet agent): live `tests/test_patchright_page_events.py` (held confirm, fail fast, answers reaching the page, chained question, navigation after the answer, timer question interrupting `sleep`/`wait-for`, popup question blocking its opener, close, rename, popup closing after its answer), unit `tests/test_thread.py` (`answer_dialog` call and argument checks) and `tests/test_page_events.py` (`outcome_unknown`). The popup-closing test fails on the pre-fix code (checked in a worktree at 0a4e414). Live: 82 passed; non-live: 329 passed, 121 skipped.
- 2026-12-06: Step 5 review (Gemini Carbon) found 9 important issues, all reproduced; most traced to abandoned work running unlocked and to answering another thread's question. Redesigned instead of patching each (see Decisions): cancel interrupted work, one honest message, answer only on the asking thread, fail fast after the closed-popup check, never interrupt `close`/`focus`, settle waits for `domcontentloaded` after a navigation. Probes reproduce the review scenarios as fixed (F1 open no longer reopens a closed thread; F3 an answer that navigates reports the new page's alert and question; F7 a closed popup raises `page_closed`; F9 an interrupted `eval` gets the check-the-page message).
- 2026-12-06: Re-review (round 2) confirmed F1, F4, F5, F7, F8, F9, F10 fixed and found N1-N5. Fixed N4 (1c408ed: an interrupted `open` left the blank history entry, so `back()` went to `about:blank`; now forgotten at commit). N1 (a form the answer submits navigates after `answer_dialog` returns) and N2 (a popup opened just before asking is announced by the next action) filed as #98 and #99 and stated in the docs; nothing is lost, only reported one call later. N3 (Patchright's driver finishes an in-flight `fill` after the answer, re-asking an `onfocus` confirm) is inherent to cancelling only the Python side; the docs' "may have run in part, check the page" covers it. N5 (a failed `close` leaves a popup's question) not reproduced; skipped.
- 2026-12-06: Tests updated to the revised contract by an independent agent (Claude Sonnet 5.5 via Paseo, after the first test agent hit its usage limit), with regression tests for F1, F3, F4, F7, F9 and N4; `tests/test_runtime.py` fakes gained `wait_for_load_state` for the N4 reorder. Live page-event, primitives, close-matching and popup suites: 153 passed twice; non-live: 329 passed.
- 2026-12-06: Re-review (round 3) found the N4 fix flawed: an on-load question could still cancel the history reset before Chrome got it (R1), and resetting at commit made a page whose inline script spins hang the CDP detach while holding the thread lock (R2). Third round with real findings in this spot, so I weighed options instead of patching again: revert and file (4.2) beat a background reset (3.6). Reverted; N4 filed as #100. Also fixed two weak tests from that review: the F1 test slept without running the bridge's loop, so it passed vacuously (now it runs another thread's call; verified it fails on 597dfdb), and a popup timer raced the click that opened it (that test folded into the popup-closes-itself test). Live: 151 passed twice; non-live: 329 passed; root: 46 passed.

## Surprises & Discoveries

- With a listener that holds the dialog, `locator.click(timeout=5000)` raises `TimeoutError` at 5 s and the dialog stays open; answering later still lets the handler finish.
- `dialog.accept()` returns ~2 ms before the page resumes; a chained confirm opens ~3 ms after the answer; `evaluate` sent after the answer returns only when the handler finishes (800 ms busy loop: returned after it), or raises "Execution context was destroyed" right after a navigation commits.
- Answering through a separate CDP session fails with "No dialog is showing", so it cannot stand in for a person; use headed Chrome under Xvfb.
- `bring_to_front` works while a question is held, so `focus` is allowed then: it is how a person gets to see the question.
- A popup's held question froze its same-origin opener too: the opener's click hung past 15 s (one renderer main thread for both). Hence design step 7 (family scope).
- Context `dialogclosed` fires when a page holding a dialog closes, before the page reports closed, and does not say whether a person answered or the page closed; so the line says both, and no separate page-close release is needed.
- Patchright's `Dialog.dismiss()` swallows a closed-target error while `accept()` raises it, so a page closing in the instant before Surf's dismiss still reads `dismissed` (review F6; accepted as a narrow race, commented in code).
- A cancelled Patchright call stops only the Python side: the driver still finishes the RPC (`fill`, `keyboard.type`) once the page resumes, if before its timeout.
- Fable verified under Xvfb: headed Chrome draws the held dialog as a real modal with OK and Cancel, it survives another tab taking the foreground, other tabs stay responsive, and `page.close()` works while it is held.

## Decisions

- **A: hold the dialog, the agent answers it.** Chosen by the user. Only A answers the question the page actually asked, once, after the agent read it.
- **B: dismiss at once, raise `dialog_dismissed`, redo inside `accept_dialogs()`.** Rejected: dismissing is destructive when Cancel discards (Carbon's own example), redoing repeats side effects done before `confirm()`, and blanket acceptance answers chained questions unread (Fable). Carbon scored B 4.50 vs A 2.55 on frozen-page risk and simplicity; steps 2-4 of the design answer those: the call returns at once, other calls fail fast, and the answer settles and re-raises on a chained question.
- **Report-only, cell keeps running (PR #96).** Superseded: the agent learns of a cancelled action only after the rest of the cell ran on the wrong belief.
- **Let interrupted work keep running, and tell the agent whether to repeat the call** (first implementation). Dropped after review: the work ran unlocked (an interrupted `open` reopened a thread closed meanwhile), and whether a `fill` or `type_text` finished depends on how fast the answer came, so "do not repeat" could not be promised. Now: cancel, and the agent checks the page.
- **Let any thread of the family answer its question** (first implementation). Dropped after review: the answer drained the caller's page events, not the asking thread's, ran under the caller's lock, and let a closed popup answer a live thread's question.
- **Forget the new window's blank history entry at commit, before the page can ask** (N4 fix, reverted). The reset could still be cancelled by an early question, and detaching the session hung on a busy page while holding the thread lock. Filed as #100.
- **Keep `accept_dialogs()` for bulk known confirms.** Rejected: superseded; a script can catch `dialog_open` and call `answer_dialog` in the same cell.

## Outcomes & Retrospective

Shipped: a `confirm` or `prompt` on a thread's page is held; the call that met it raises `dialog_open` and is cancelled; the thread and its popup threads fail fast until the asking thread calls `answer_dialog()`; the answer settles on the resumed handler and the page it navigated to. `accept_dialogs()` is gone; alerts, `beforeunload` and error pages keep #96's reporting. ADR 0014 replaces ADR 0013.

Known gaps, filed: a form the answer submits navigates after `answer_dialog` returns (#98); a popup opened just before the question is announced by the next call (#99); `back()` after a new thread's first page asked on load reaches `about:blank` (#100). Inherent: Patchright's driver can finish an interrupted `fill` or `type_text` after the answer, so the error tells the agent to check the page.

Lessons:
- Letting interrupted work run on was the first design's main flaw: it acted unlocked and made "do not repeat" unprovable. Cancelling, and telling the agent what Surf cannot know, was simpler and correct.
- Same-site popups share their opener's renderer thread, so a page-level freeze is a family-level freeze.
- Three review rounds on one spot (blank history entry) said stop patching: reverting and filing beat a third fix.
