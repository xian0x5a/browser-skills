# Surf Python API

Reference for method signatures, return values and state contracts. For execution, human handoff, recovery and cleanup policy, follow [SKILL.md](../SKILL.md). For dependency or installation problems, read [launcher setup](launcher.md).

`surf_agent.Thread` owns a named browser page/window; `surf_agent.Browser` administers runtime and profile configuration. Import them with `Snapshot`, `SurfAgentError` and `ErrorCode` from `surf_agent`.

Each method is a heading holding its exact call signature, so one grep returns its contract: `grep -n -A3 '^### .*wait(' docs/python-api.md`.

## Thread

Targets: with Patchright, `target` is `@<ref>` for a ref the latest snapshot printed (`[ref=e12]` → `@e12`) or a CSS selector; any other `@` name is refused as stale. Use targets from observed page state.

Except `emit()` and the page event lines of action output, methods return values without printing. Use explicit `print()` for values worth reporting; avoid exposing secrets from evaluation, snapshots, or cookie data.

Action output, the return value of `open`, `click`, `click_at`, `fill`, `upload`, `type_text`, `press`, `scroll`, `wait`, `sleep`, `back` and `answer_dialog`, is one status line such as `clicked`, then a page event line for each thing the page did that the script would not otherwise see:

- `opened popup Thread("<name>/<n>"): <url>`: the thread's page, or one of its popups, opened a popup.
- `opened and closed popup Thread("<name>/<n>"): <url>`: such a popup closed itself before an action output named it, as a sign-in window that alerts and closes does. The lines its page left follow, indented by two spaces. A popup that closes while it loads can go unreported, and the error status of its page can be missing.
- `dialog <type> "<message>": dismissed` or `: accepted`: Surf answered the dialog itself: it dismisses an `alert`, and a `confirm` or `prompt` a popup asks before it becomes a popup thread, and accepts `beforeunload` so the page can be left.
- `dialog <type> "<message>": answered in the window, or its page closed`: a question Surf held for [`answer_dialog`](#threadanswer_dialogaccept--prompt_textnone---str) closed without it, as when a person answered it.
- `navigated to <url>: HTTP <status>`: the page loaded a document with status 400 or above, such as a login wall (401), a block (403), a missing page (404) or a rate limit (429).

On a public site (any http(s) host under a public suffix; not `localhost`, IP addresses, `.test` or `.local` names), actions are paced: `open`, `click`, `click_at`, `fill`, `upload`, `type_text`, `press`, `scroll` and `back` start at least 0.4–1 s after the thread's previous one ended. Page loads of one site, the browser's site (`docs.example.com` and `www.example.com` are one), are spaced 2–4 s apart across every thread of the browser: `open` and `back` wait for the site's next free slot, in the order they asked, and a page a click, a form or a redirect loaded also counts, delaying the next `open` or `back`; the click itself never waits for the site. Reads, `wait`, `sleep`, `evaluate` and `answer_dialog` run at once. An `open` or `back` whose slot is more than 20 s away raises `site_busy`.

Each page event line is also printed to stderr as `Thread("<name>"): <line>`. A line comes with the thread's first action after the event, so a dialog a timer opens after an action returned shows up on the next one. A failed action prints its page event lines the same way before it raises: an error page is often why a `wait()` timed out. Past 20 lines per thread, one line counts the rest.

### `Thread(name='default')`

Named ownership handle, not a raw tab selector. Handles for the same name in one Python process share its emission baseline. Names you choose use letters, numbers, `.`, `-` and `_`. A popup or tab the thread's page opens, directly or through its popups, becomes a popup thread named `<name>/<n>`, numbered from 1 as the popups appear and never reused while the browser runs (it stops once Chrome has no tab left, however they closed); only Surf creates those.

Every method works on a popup thread while its page is open, and `open(url)` navigates the popup. Once the popup has closed, every method but `is_open()`, `close()` and `popups()` raises `page_closed`, as does a call in flight when it closes; the message names the thread's pages still open. A popup thread never reopens, since a new window would have lost `window.opener`.

### `thread.open(url, *, timeout_ms=None) -> str`

Navigation output; creates a window if missing; resets the emission baseline. Waits up to `timeout_ms` (default 30 s) for the page to reach DOMContentLoaded; past that, it stops loading the page and raises `action_timeout`, leaving the thread on what had loaded, or on the page before when nothing had, ready for its next call. Chrome cannot stop a page frozen in a script; the error then says the page may still be loading. Give a site that is slow to answer a larger `timeout_ms`.

### `thread.is_open() -> bool`

Checks without opening a window or starting a bridge. An unavailable bridge returns false without proving the page is gone. Also false once the thread's window was closed outside Surf, as by a human. The bridge still remembers the thread: `close()` it, or its next page command opens a new window (blank, unless that command is `open(url)`) and closes the popups the old page left. Malformed responses raise.

### `thread.click(target) -> str`

Action output. `target` is a snapshot ref such as `@e12` or a CSS selector; see Targets above.

### `thread.click_at(x, y) -> str`

Clicks the viewport point (`x`, `y`) in CSS pixels, the same space as a viewport `screenshot()` image, so a point read off that image passes through unchanged. A full-page image is offset by the scroll position; read points from a viewport shot. Use it only for page content no ref or selector reaches, such as an extension popup inside a closed shadow root. A point outside the viewport raises code `not_visible`; a negative or non-numeric coordinate raises before the browser is touched. Action output.

### `thread.fill(target, text) -> str`

Replaces the field's value; on a `<select>`, picks the option whose value or visible label equals `text`. Action output. `target` is a snapshot ref such as `@e12` or a CSS selector; see Targets above.

### `thread.upload(target, paths) -> str`

Sets the files of an `<input type=file>`; `paths` is one path or a list, and an empty list clears the selection. Target the input itself, not the button or dropzone that styles it: it works while the input is hidden, so a CSS selector such as `input[type=file]` reaches inputs a snapshot does not list. Relative paths resolve against the caller's working directory; a missing file raises `FileNotFoundError` before the browser is touched. Action output. Patchright-only.

### `thread.type_text(text) -> str`

Types into the focused element; action output.

### `thread.press(key) -> str`

Presses one key, such as `Enter`; action output.

### `thread.scroll(direction) -> str`

`direction` is `up`, `down`, `top`, or `bottom`.

### `thread.wait(text=None, *, gone=None, url=None, timeout_ms=None) -> str`

Waits until every given condition holds: `text` becomes visible (case-insensitive substring of an element's text, where child texts can join without the space a snapshot name shows), `gone` text stops being visible, `url` glob (`fnmatch`, full URL) matches. `timeout_ms` defaults to 10000. Failure raises code `wait_timeout` naming unmet conditions, current URL and title. Needs at least one condition. `gone`, `url` and `timeout_ms` are Patchright-only.

### `thread.sleep(milliseconds) -> str`

Pauses for a fixed nonnegative number of milliseconds. Prefer `wait()` on a page condition; sleep only when no condition marks the change.

### `thread.back() -> str`

Navigation output; resets the emission baseline.

### `thread.answer_dialog(accept, *, prompt_text=None) -> str`

Answers the `confirm()` or `prompt()` this thread's page asked, which its `dialog_open` error quoted: `accept=True` is OK, `accept=False` is Cancel, and an accepted prompt gets `prompt_text`, or its own default value when `None`. Until then, every call of the thread and of its popup threads raises `dialog_open` without running, except `close()`, `focus()`, `is_open()` and `popups()`: a popup and its opener can freeze together, so a question in either blocks both, and the message names the handle that asked, such as `Thread("shop/1")`, to answer on. The call the question interrupted stopped there and may have run in part, since the page carries on from the question with your answer: check the page before repeating it. `answer_dialog` returns once the page has run the code your answer resumed and loaded the page that code navigated to (or, for a question asked while the page loaded, the rest of that page), with the output `answered <type> "<message>": accepted` (`accepted with "<text>"` for a prompt) or `: dismissed`, then the page event lines of what followed; a page that asks again makes it raise `dialog_open` for the new question. Its output also announces a popup the page opened just before asking. What starts later, such as a navigation after a network request, shows up with the thread's next call. With no question on this thread, it raises; a person who answered in the window first is reported by the thread's next action. A script that expects a confirm catches the `SurfAgentError` whose `code` is `ErrorCode.DIALOG_OPEN` and answers in the same cell.

### `thread.text(target=None) -> str`

Visible text: the whole body, or one region by snapshot ref or CSS selector (`"@e5"`, `"article"`). Prefer the ref: a selector matches HTML tags, not the ARIA roles a snapshot prints. Targets are Patchright-only.

### `thread.screenshot(path, *, full_page=False) -> str`

Saves a viewport or full-page image in CSS pixels, not device pixels, so on a scaled display image coordinates still match `click_at`; returns backend output. Raises code `page_zoomed` when the page's browser zoom is not 100%.

### `thread.evaluate(code) -> Any`

Decoded JavaScript value: nested objects/arrays, strings, numbers, booleans, or `None`.

### `thread.responses() -> list[dict[str, Any]]`

API responses the page fetched since the last `open()`, oldest first, capped per page (oldest evicted). Keeps JSON, XML, plain-text and other API-like text responses; drops static assets, the page document and telemetry. Each entry: `key`, `method`, `status`, `url`, `content_type`, `size`, and `shape` (keys and value types, first list item as the sample) or `body_omitted` (`pending` while a long-poll or streaming body is still loading, `too_large`, or `unavailable: <reason>`). Capture is always on and read-only: it records what the page itself requested. Patchright only.

### `thread.response_body(key) -> Any`

Full body of one listed response: parsed JSON, or text. Raises `SurfAgentError` naming the reason when the body was not kept, and `not_found` when the key is gone.

### `thread.snapshot() -> Snapshot`

Complete `Snapshot` with identity metadata and full `.text`; silent, without baseline changes. See [Snapshot output](#snapshot-output).

### `thread.emit(snapshot, *, full=False, sink=None) -> None`

Writes the captured observation to stdout or a text sink; `full=True` forces complete output. See [Snapshot output](#snapshot-output).

### `thread.focus() -> None`

Brings the remembered page forward.

### `thread.popups() -> list[Thread]`

The open popup threads of this thread, oldest first; on a popup thread, those of the thread it belongs to. An action whose output reports it opened a popup, as `opened popup Thread("<name>/<n>"): <url>`, has already added it here. A popup whose page takes over 3 s to start loading is added once it does, and a later action announces it. A tab that never loads a page, such as one answered `204 No Content`, never becomes a popup thread and closes with its thread.

### `thread.close() -> None`

Closes the managed page, with the popups and tabs it opened, and clears the emission baseline; raises on bridge failure. With no bridge running there is nothing to close, and it starts none. On a popup thread, closes that popup and the popups it opened.

## Snapshot output

`snapshot()` always captures a complete value. `emit()` never recaptures: its first output is full; later output compares against the last snapshot successfully emitted for that thread name in this Python process, by any handle. A silent capture does not establish a baseline.

```python
from surf_agent import Thread

thread = Thread("research")
thread.emit(thread.snapshot())
thread.click("@e12")      # ref from the emitted snapshot
current = thread.snapshot()
thread.emit(current)              # useful diff, or full fallback
thread.emit(current, full=True)   # explicitly complete output
```

Every emission has matching boundaries, including full snapshots, fallback output, empty snapshots and no-change observations. Diffs use ordinary unified-diff headers naming the observations:

```text
--- BEGIN observation 2 ---
--- observation 1
+++ observation 2
@@ -1 +1 @@
-Old heading
+New heading
--- END observation 2 ---
```

Numbers start at 1 in each Python process and are shared across handles and sinks. Diff headers identify the last successful emission for that thread name, which need not be the preceding number. Unchanged observations include the same header pair and a compact no-changes note. There are no titles or thread-name fields. These are readable output boundaries, not an escaping or security protocol for page text.

Automatic diff falls back to full output if page identity/origin changes, the diff is too large, saves too little, or has too many hunks. There is no forced-diff mode. Nonempty output gets a terminating newline when needed, without changing the snapshot. The baseline advances only after a successful sink write.

Failed or incomplete writes leave the baseline unchanged; observation numbers may have gaps so a partly written frame's number is never reused. `emit()` returns `None`, and all frames append to the selected sink; it does not pause the script for an agent decision.

The value of a password field, a field the page hides with `-webkit-text-security`, or a field whose `autocomplete` names a one-time code or a card's number or security code (`one-time-code`, `cc-number`, `cc-csc`) prints as `••••••••` at any length, so a snapshot tells a filled field from an empty one without carrying the secret. On a page with such a field, a text-like field with no ref prints the same mask, because the browser can't confirm what it is. A masked field's enclosing `row`, `cell`, `link`, `button` or similar prints the mask as its name, because those names are built from the field's content. The mask covers snapshots only: `thread.evaluate` returns what the page holds, so don't read a password through it. Treat it as a safeguard, not a guarantee: a revealed password is a text field, and unusual markup can place a value in another node's name.

Capture the frame as a value by passing a sink:

```python
import io

buffer = io.StringIO()
thread.emit(thread.snapshot(), sink=buffer)
frame = buffer.getvalue()  # the same text, boundaries and any fallback header included
```

Baselines belong to the Python process, keyed by thread name: not to the handle, persistent thread storage or the browser. A fresh script's first emission is full. A persistent session keeps each thread's baseline across cells, including through `--reset` and handles rebuilt with `Thread(name)`; a timed-out cell ends the interpreter and its baselines, so the first emission in a new session is full by construction. Every sink advances the same baseline, so a frame captured into a buffer becomes the base of the next stdout diff.

## Browser administration

Methods are silent; print their result only when needed.

Successfully closing a thread, by `thread.close()` or `close_matching()`, removes its bridge-held entry. An unavailable bridge yields an empty inventory, not proof that every browser page is closed.

Profile guidance: [browser runtime](patchright-backend.md), [manual 1Password setup](1password-setup.md), [cookie consent and failures](cookie-import.md).

### `Browser()`

Constructs without opening a window.

### `browser.setup() -> None`

Validates the Patchright dependency and a Chrome executable. Does not install Chrome.

### `browser.profile() -> ProfileInfo`

Fields `profile_dir`, `bridge_port`, `app_id`.

### `browser.open_profile(url='about:blank') -> None`

Opens the dedicated profile for manual setup without automation/debugging. Tabs from the previous launch are not restored.

### `browser.cookie_source() -> CookieSourceConfig | None`

The configured cookie source, if any.

### `browser.set_cookie_source(source, profile, *, domains=(), all_domains=False, exclude_domains=(), exclude_google=True) -> CookieSourceConfig`

Validates and persists an explicit access scope. Provide domains or all-domain consent, exclusively. `exclude_domains` and, by default, Google sign-in hosts are never imported, since importing Google cookies [signs the source browser out](cookie-import.md#google-sign-in-is-never-imported-by-default). Linux and macOS only.

### `browser.reset_cookie_source() -> None`

Disables future imports, not already imported cookies.

### `browser.import_cookies() -> CookieImportResult`

Explicit refresh; the result has `imported_rows`, `skipped`, `destination`.

### `browser.import_cookies_for(domain) -> CookieImportResult`

Adds one consented domain to the configured scope, stops the browser, and imports. Stopping would close every page, so it raises `browser_in_use`, naming what is open and changing nothing, while a thread, a tab in Surf's window, or another call is open. A failed import leaves the scope as it was too. It also refuses a domain the scope excludes.

### `browser.stop_bridge() -> None`

Stops the automation bridge and its Chrome.

### `browser.threads() -> list[ThreadInfo]`

`ThreadInfo(name, page_id, url, title)` entries for the threads whose page is open in the running bridge, popup threads included; does not start a bridge or scan every browser page. A page too busy to answer within 1 s, such as one stuck in a script, is listed with an empty title.

### `browser.close_matching(pattern) -> None`

Closes remembered pages whose thread names match the glob, with the popups and tabs they opened. Popup threads match too: `app/*` closes every popup of `app`.

## Errors

`SurfAgentError` signals Surf operational failures; invalid Python argument types/values can raise normal Python exceptions. Branch on `error.code` (an `ErrorCode`, or `None` when uncategorized), never on message text:

- `stale_ref`: Ref is not in the current page. Take a new snapshot and use its refs.
- `not_found`: Selector matches nothing, or a `response_body` key was cleared by `open()` or evicted. Snapshot and pick a real target, or list `responses()` again.
- `not_visible`, `not_enabled`, `not_editable`: Element exists but cannot take the action. Reveal it, wait for it, or target the real control.
  From `click_at`, `not_visible` means the point lies outside the viewport; read it again from a fresh viewport screenshot.
- `intercepted`: Another element covers the target; the message names it (often a cookie banner or modal). Dismiss it first.
- `action_timeout`: Element looked actionable but the action did not finish, or the page `open()`, `back()` or `answer_dialog()` led to has not loaded in time. `open()` and `back()` then stop loading it (after 30 s, or `open()`'s `timeout_ms`), so the thread shows what had loaded, or the page before, unless the message says the page may still be loading, as after `answer_dialog()`. Snapshot before retrying.
- `wait_timeout`: A `wait()` condition never held; the message shows what the page showed.
- `page_closed`: The page closed during the call. Inspect with `is_open()` before reopening. A popup thread never reopens; the message names its thread's pages still open.
- `page_zoomed`: From `screenshot()`: the page's browser zoom is not 100%, so the image would show the wrong area. Surf clears saved zoom when it starts Chrome, so someone changed zoom during the session: for this site, or Chrome's default in Settings. Ask them to press Ctrl+0 (Cmd+0 on macOS) in the window, or set Settings > Appearance > Page zoom to 100% if that does not help. Otherwise call `browser.stop_bridge()`, which closes every thread, and reopen the page.
- `dialog_open`: A `confirm` or `prompt` waits for an answer, quoted in the message with the handle to answer it on. Answer it with [`answer_dialog`](#threadanswer_dialogaccept--prompt_textnone---str), then check the page before repeating the call that raised.
- `browser_in_use`: From `import_cookies_for`: Surf's browser has a thread, a tab or another call open, and stopping it for the import would close them; the message says what. Nothing changed. Don't close other tasks' threads or the user's tabs to get past it: report it to the user.
- `site_busy`: From `open()` or `back()`: page loads of the site queued from other threads put this call's slot more than 20 s away. Nothing loaded; an `open()` that had to create the thread's window may leave it blank. Retry later, or load the site from fewer threads at once.
- `bridge_unavailable`: The browser bridge is not reachable. The call did not reach the browser.
- `outcome_unknown`: The call reached the browser but its result was lost. It may have taken effect; follow the [recovery workflow](../SKILL.md#recovery).

An uncaught `SurfAgentError`, in your script or a thread it starts, prints the frames up to your call into Surf and `ErrorName [code]: message` (`[code]` only when the error has one), plus a `Caused by:` line for any error it wraps; other exceptions print their full traceback.
