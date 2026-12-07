---
status: accepted
---

# Hold questions for the agent to answer

A `confirm()` or `prompt()` on a thread's page stays open until the agent answers it: the call that met it raises `dialog_open` at once with the question, and `thread.answer_dialog(accept=...)` answers it, after which the page continues from the question. Surf still answers `alert` (dismiss) and `beforeunload` (accept) itself and reports them, like error pages, as page event lines. Only an answer given after reading the question can be right both ways: Cancel is the destructive answer for `if (confirm("Save before closing?")) save(); closeEditor();`, OK for a delete. The deciding reason, as in ADR 0012, is how agents run Surf: several actions per cell, the output read only once the cell ends, so a stopped cell is the one signal sure to reach the agent before it acts on a wrong belief (issue #97).

## Considered options

- **Hold the question, the agent answers it.** Chosen. The action runs once, and the answer is the one the agent chose for the question the page actually asked.
- **Dismiss at once, raise `dialog_dismissed`, and redo the action inside `with thread.accept_dialogs():`.** Rejected: dismissing is itself destructive when Cancel discards, redoing repeats whatever the handler did before `confirm()`, and blanket acceptance also answers chained questions nobody read. It scored higher on simplicity and on never leaving a page frozen; holding answers those by failing fast (below).
- **Dismiss, report the answer as a page event line, accept inside `with thread.accept_dialogs():`** (ADR 0013, PR #96). We shipped this and dropped it: the cell kept running on the belief that the action happened, and the agent learned of the cancelled delete only after acting on it.
- **Keep `accept_dialogs()` beside `answer_dialog()` for scripts that expect a confirm.** Rejected: a script catches `dialog_open` and answers in the same cell.

## Consequences

- A held question freezes its page: reads such as `evaluate`, screenshots and snapshots hang, so every other call fails fast with `dialog_open` before touching the page; only `answer_dialog`, `close` and `focus` (so a person can see the question) run, and neither of the last two is ever interrupted. `list` and `state` keep working.
- A popup shares its same-site opener's event loop, so a question in either freezes both. A question therefore blocks the thread and all its popup threads, but only the thread that asked answers it, so the answer runs under that thread's lock and reports that thread's page events; the error names its handle.
- The call the question interrupted is cancelled, so none of Surf's own steps runs behind the agent's back: left running, an interrupted `open` reopened the window of a thread the agent had closed meanwhile. Input Patchright already sent still reaches the page once answered, and the rest of a Patchright action, such as the text of a `fill` whose focus asked, goes in only if answered before that action's timeout. So Surf cannot say whether the call finished, and the agent checks the page before repeating it.
- `answer_dialog` returns once the page has run the handler the answer resumed, and loaded the page it navigated to, or the rest of its own page when it asked while loading, so that page's events and questions belong to the answer. Like a click, it waits for a form the answer submits (issue #98) and for a page Chrome restores from its back/forward cache. It also announces a popup the page opened just before asking, which a question keeps from loading until answered (issue #99). A navigation that starts later, such as after a network request, shows up with the thread's next call.
- A new thread whose first page asks on load keeps the window's blank first history entry, so `back()` can reach `about:blank` (issue #100, not planned: forgetting it safely needs a CDP session kept for the window's life, and reopening the page recovers).
- A question answered outside Surf, by a person in the window, is released and reported as `answered in the window, or its page closed`: Patchright's `dialogclosed` does not say which.
- Once a dialog listener is registered, Patchright stops answering dialogs itself, so the bridge answers every dialog it does not hold, on pages no thread holds too, recording the line before answering, since answering is what lets the action return.
- Page event lines go to stderr, not stdout, which can carry the script's data; the cost is order, as the session prints a cell's stdout first. A failed action carries its lines beside the error, never in its message, which clients compare exactly.
- Lines are kept per thread, not per page, so they survive a page that closed or was replaced before the thread's next action. Lines of a popup not yet adopted wait on its page and pass to its thread on adoption; what happens before a popup's first navigation commits goes unreported (issue #95), and a question there is dismissed, not held.
