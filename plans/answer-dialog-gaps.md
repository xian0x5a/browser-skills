---
status: done
---

# Close the answer_dialog gaps: a form the answer submits (#98), a cached page it returns to, and a popup opened before the question (#99)

## Goal

`answer_dialog` returns only after what the answer set off has happened, the way `click()` does:

1. **G1 (in PR #101, branch `feat/hold-question-dialogs`).**
   - A form the answer submits has navigated (#98).
   - An answer that goes back to a page Chrome restores from its back/forward cache (BFCache) settles instead of timing out.
2. **G2 (follow-up PR stacked on `feat/hold-question-dialogs`).** A popup the page opened just before asking is announced by the answer (#99).

#100 (`back()` reaching `about:blank` after an on-load question) is closed as not planned; the issue records the design in case it ever matters.

## Intention

After `answer_dialog(accept=True)` on a confirm-guarded delete form, the agent's next read must show the result page, not the old form. Otherwise the agent may conclude the submit failed and submit again. A plain click already waits for the commit; the answer should match it.

## Scope & Constraints

- The runtime is in `packages/surf-agent/src/surf_agent/backends/patchright/bridge.py`.
  - G1 touches `_settle_after_answer` and the `back` branch of `_call_async`, which share a readiness check.
  - G2 touches the popup accounting: `_act_and_announce`, `_wait_for_popups_adopted_since`, `_adopt_if_popup`, the closing and stopping paths, and `tabs.py` if needed.
- Docs:
  - `skills/browser/docs/python-api.md`: the `answer_dialog` and `popups` sections.
  - `docs/adr/0014-hold-questions-for-the-agent-to-answer.md`.
- The runtime pin `skills/browser/runtime-revision` takes the newest `packages/` commit, in the commit right after it. Push the runtime commit and its pin together.
- Local pages only. Live tests need `SURF_TEST_LIVE_PATCHRIGHT=1`.
- Tests are written by an independent agent before the fix, and must fail for the expected reason. Review is by another agent.

## Work Plan

### G1

1. The test agent adds two live regression tests to `packages/surf-agent/tests/test_patchright_page_events.py` and sees them fail on the current code:
   - A form guarded by a confirm, posting to a slow page that alerts on load: the answer's output carries that alert, and the page is already on the destination.
   - An answer that runs `history.back()` to a cached page returns promptly, without `action_timeout`.
2. Fix `_settle_after_answer`:
   - Evaluate one `MessageChannel` round trip, then `evaluate("0")`. The round trip lets the queued form submission start; Chrome then holds the second call until that navigation commits or ends.
   - On "Execution context was destroyed", use the readiness check `back()` uses, now shared, instead of `wait_for_load_state("domcontentloaded")`.
3. Update the docs: drop "a form your answer submitted" from the later-reported list in python-api.md and from ADR 0014.
4. Run the live page-events suite and the non-live suite. Independent review.
5. Commit, pin, push. Add "Closes #98" to PR #101.

### G2

1. Branch `feat/announce-popups-after-answer` from `feat/hold-question-dialogs`. The test agent writes regression tests and sees them fail:
   - A popup opened just before a confirm is announced by `answer_dialog` and listed by `popups()` right after.
   - The same holds across a chained second question.
   - A popup that never loads costs one 3 s wait, not one per action.
2. Implement the settled-popups design (see Decisions). Update python-api.md and ADR 0014.
3. Tests, review, commit, pin, push, and open a PR based on `feat/hold-question-dialogs`, closing #99.

## Validation

- Scoped live suites: `SURF_TEST_LIVE_PATCHRIGHT=1 uv run pytest tests/test_patchright_page_events.py`, plus the popup suites for G2.
- Non-live: `uv run pytest` in `packages/surf-agent`, and the root `tests/`.

## Progress

- 2026-12-06: Investigation done; evidence is in `~/.agents/artifacts/outputs/browser-skills/2026-12-06/question-gap-fixes/`.
  - The `MessageChannel` round trip then `evaluate("0")` waited about 272 ms for a slow form's commit, waited until a 204 request ended (about 118 ms), and cost 14 ms with no navigation. Without the round trip, `evaluate("0")` returned after 1 ms in the old document.
  - Today's settle timed out on a BFCache `history.back()`.

- 2026-12-06: G1 implemented; two regression tests (form submit, BFCache back) failed on HEAD and pass. Review (Gemini Carbon) found and reproduced two important bugs in that draft:
  - The readiness check ran through `wait_for_function`, which evaluates in the page's main world with `eval`, so a CSP without `unsafe-eval` or a page that redefines `performance` broke it. This also affected `back()` before this change.
  - The settle step skipped the readiness wait when the page had asked while still loading.
  Fixed: the readiness check is an isolated-world `evaluate` that waits for `DOMContentLoaded`, it runs after every answer, and `back()` bounds it at 30 s. The retry loop spun about 16,000 times in the case where Patchright loses a document without a navigation; it is now paced at 0.1 s after the first retry. Filed #102: a `javascript:` URL that returns a string breaks the thread's reads, also after a plain click.
- 2026-12-06: Second review (Carbon) found the settle step sound, plus two issues:
  - R1: `back()`'s 30 s load wait outlasts the client's 15 s transport timeout. This was there before, and `open()` has it too, so it is filed as #103 and the bound stays as it was.
  - R2: a page that stops `DOMContentLoaded` on `document` hid it from the readiness check. Fixed by listening on `window` in the capture phase, with `load` as a fallback.
  Two more regression tests (an on-load question, and `back` to a still-loading page whose CSP forbids eval) fail on HEAD and pass. Live: 55 passed; non-live: 329 passed; root: 46 passed. G1 done. Reviews after this go to Neon or Opus, not Carbon (user's request).
- 2026-12-06: G2 implemented on `feat/announce-popups-after-answer`. The regression test (a popup opened just before the question, alone or before a chained second question) failed on G1 and passes; it needs a popup slower than the answer's settle (0.5 s), because with G1 a fast popup was already announced. The guard (a 204 popup costs only the action that opened it) passes. Full live suite: 462 passed.
- 2026-12-06: Review (Neon) found two regressions in that draft, both reproduced by new tests:
  - The set of popups to wait for was computed once, so a popup opened during the wait was missed.
  - An action on a sibling thread waited for a popup another call was already waiting for.
  Fixed: the set is recomputed each round, and the popups an action is waiting for are published in `_awaited_popups` while it waits.
- 2026-12-06: Second review (Neon) found no important issues. Nit fixed: the unsettled set is read again after each Chrome list, so a popup opened during the round trip is waited for too. Full live suite: 464 passed; root: 46 passed. G2 done.

## Surprises & Discoveries
- Patchright's `wait_for_function` runs in the page's main world through `eval`, unlike `evaluate`, which uses an isolated world.

- Chrome holds a DevTools `evaluate` while a navigation is in flight. That is why one task's round trip is enough, with no CDP event needed.
- `location.replace` from a blank window drops `SameSite=Strict` cookies, so it is ruled out for #100.
- Playwright's `CDPSession.detach()` awaits `Runtime.runIfWaitingForDebugger` before detaching, so it hangs while the page is frozen (#53).

## Decisions

- **#98: a `MessageChannel` round trip then `evaluate("0")`** (Neon's proposal; verified). Scored 4.5, against 3.7 for watching CDP `Page.frameRequestedNavigation` on a session kept from page creation.
  - The CDP route was rejected: it needs a session per page, and a session attached during the freeze misses the event.
  - `MessageChannel`, not `setTimeout`, because Chrome throttles timers in background windows.
  - Fails open: a navigation started later than one task, such as `fetch().then(navigate)`, is reported by the next call, as after `click()`.
- **#99: a per-root set of settled popup target ids replaces the per-call baseline** (Neon's proposal). Scored 4.3, against 3.6 for remembering the interrupted call's baseline. It also covers chained questions and popups opened from `eval`, and a popup that never loads costs one timeout instead of one per action.
- **#100: closed as not planned.** A fix needs a CDP session kept from creation plus a background reset at first commit. That is about 20 lines for a narrow symptom, and reopening the page recovers. `location.replace` was rejected because it drops `SameSite=Strict` cookies.

## Outcomes & Retrospective

Shipped:
- **G1 (PR #101, closes #98).** `answer_dialog` lets the page run one more task, then waits until the document is ready, in the isolated world. That covers a form the answer submitted, a 204 or a download, a page restored from the back/forward cache, and the rest of a page that asked while loading. `back()` shares the readiness check, so it no longer breaks on pages whose CSP forbids eval.
- **G2 (follow-up PR, closes #99).** Every action waits for the family's unsettled popups: popups not yet held by a thread, closed, or waited out once. So the answer announces a popup the question froze before it loaded.

Closed or filed:
- #100: closed as not planned.
- #102: a `javascript:` URL that returns a string breaks the thread's reads.
- #103: `open()` and `back()` can wait past the client's 15 s transport timeout.

Lessons:
- Each fix that waits on the browser had a failure case that only a reviewer's live probes found: main-world eval, an event the page stops, a retry loop that spins, a popup list computed once. Asking reviewers to reproduce every finding kept the rounds short.
