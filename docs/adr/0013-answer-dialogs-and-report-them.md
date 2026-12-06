---
status: accepted
---

# Answer dialogs for the agent and report them

Surf answers every dialog a page opens the way Patchright does when nobody listens: it dismisses `alert`, `confirm` and `prompt`, and accepts `beforeunload` so the page can be left. Unlike before, it now reports each answer as a page event line in the next action's output, which the agent's script also prints to stderr, and does the same for a page load that ends on HTTP 400 or above. An agent that wants a confirm accepted repeats the action inside `with thread.accept_dialogs():`. Before this (issue #90), a `confirm()` before a delete was dismissed silently and the click still returned `clicked`, so the agent believed it had deleted. The deciding reason, as in ADR 0012, is how agents run Surf: several actions per cell, the output read only once the cell ends, and action return values rarely printed.

## Considered options

Weighted for the agent learning the real outcome (35), no page left frozen (20), destructive confirms safe by default (20), healthy cells running to the end (15) and API simplicity (10):

- **Dismiss, report the answer as a page event line printed to stderr, accept on request.** Chosen (4.55).
- **Raise a `dialog_dismissed` error.** Rejected (4.45): it stops cells on harmless dialogs, such as an alert or a "Restore draft?" confirm, and has no counterpart for an error page, where the action did happen.
- **Return the lines without printing them**, as popup announcements did. Rejected (3.95): scripts rarely print action output, so the agent still believes the delete happened.
- **Keep the dialog open for the agent to answer**, as BrowserMCP does (per issue #90). Rejected (3.8): while a dialog is open, the page's script waits and the action that opened it does not return. The agent would answer from another call, and a cell that never does leaves the page frozen.

How accepting is requested:

- **A flag that a client-side `with` block adds to each call inside it.** Chosen. It covers dialogs that open during `fill`, `upload`, `wait` and `sleep`, and carries a prompt's text.
- **An `accept_dialogs=True` argument on `click`, `click_at` and `press`.** Rejected: it misses dialogs from the other actions and from a request that finishes after the click returned.
- **Accept-state held by the bridge, set by `accept_next_dialog()` or a block that tells the bridge when it starts and ends.** Rejected: a script that dies inside leaves the state set, and it accepts a later destructive confirm.

Lines go to stderr, not stdout: stdout can carry the script's data, and Surf's own messages already use stderr. The cost is order: the session prints a cell's stdout before its stderr, so the lines come after the observations the cell emitted.

## Consequences

- Once a dialog listener is registered, Patchright stops answering dialogs itself. The bridge answers every dialog, including those on pages no thread owns, and records the line before answering, because answering is what lets the action return.
- Popup announcements, which were only returned, now print too.
- Inside the block, a dialog that opens between two calls is still dismissed.
- A failed action prints its page event lines too, since a dismissed confirm is often why a `wait()` timed out. They travel beside the error, not in its message, which clients compare exactly.
- Lines are kept per thread, not per page, so they survive a page that closed or was replaced before the thread's next action. Lines of a popup the bridge has not adopted yet wait on the page and pass to its thread on adoption; what happens before a popup's first navigation commits, or in a popup that closes before an action announces it, goes unreported (issue #95).
