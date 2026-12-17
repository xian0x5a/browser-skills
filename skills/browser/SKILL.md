---
name: browser
description: "Drive a real Chrome browser: read and act on websites, local files and dev servers; click, type, screenshot; log in to the user's accounts; test and debug UI you build. Social media and other bot-blocking sites, such as Reddit and X, refuse curl and fetch tools, including their JSON endpoints."
---

# Browser

Follow the workflow below; open linked `docs/` only when the stated task or problem applies. The skill drives Chrome through the Surf runtime (`surf_agent`).

Run Python through `scripts/run.py`. Named browser threads persist between calls; Python variables, handles and their emission baselines live with the interpreter that ran the code.

## Prepare

Set `BROWSER_SKILL` to the absolute directory containing this installed `SKILL.md`, not the working directory. Runs on Linux and macOS; Windows is unsupported. Requires Python 3, `uv`, and Google Chrome; the launcher manages Python dependencies.

The launcher installs the runtime this skill ships in `packages/`. If it reports that runtime missing, the skill is incorrectly installed; report that instead of working around it. For dependency failures, read [launcher setup](docs/launcher.md).

Run setup once, or after installation changes:

```bash
python3 "$BROWSER_SKILL/scripts/run.py" - <<'PY'
from surf_agent import Browser

browser = Browser()
browser.setup()
print(browser.profile())
PY
```

For profile configuration or startup problems, read [browser runtime](docs/patchright-backend.md).

## Sessions

Choose one mode per task:

- **Session** — the default for multi-step work: `run.py --new-session -` creates a session interpreter and reports its id, and later cells pass `--session ID`.
- **Fresh interpreter** — `run.py FILE|-` starts a new interpreter for that call; suits a one-shot script. Import and initialize handles each time; write intermediate data to files when a later call needs it.

Either mode runs the skill's own interpreter, which holds the standard library and `surf_agent`. Name any other package with `--with PACKAGES` ([uv's syntax](docs/launcher.md#dependencies-and-execution)) on the call that creates the interpreter: `--new-session` or a fresh run.

A session is one Python process kept alive between calls, as in a notebook: each call is a cell. The first cell imports, binds `thread = Thread(name)` and opens the page; every later cell calls the bound `thread` and earlier helpers directly, with no import line. Create the session once and keep its id: `--new-session` prints it as the first stdout output of that call.

```bash
python3 "$BROWSER_SKILL/scripts/run.py" --new-session --name research - <<'PY'
from surf_agent import Thread

thread = Thread("research")
thread.open("https://example.com")
thread.emit(thread.snapshot())
PY
# --- BEGIN session metadata --- / session_id: research-1f3a9c02 / --- END session metadata --- …
# … - link "Learn more" [ref=e6] …
```

```bash
python3 "$BROWSER_SKILL/scripts/run.py" --session research-1f3a9c02 - <<'PY'
thread.click("@e6")  # ref from the snapshot above; `thread` is still bound
thread.emit(thread.snapshot())  # a diff against the observation above
PY
```

The id is the session's only handle: an unknown id is refused rather than started, so reuse only ids this task created. Another task's interpreter holds its own bindings and emission baselines, so attaching to it yields diffs against observations this task never received. If the id is lost, `--list-sessions` lists each live session with its working directory; a task that waits on a human should create its session with a longer `--ttl`. `--session ID --reset` discards bindings but keeps the interpreter, its id and its emission baselines.

Send a cell on stdin, or a file as `- < cell.py`. Cells run one at a time. For defaults, output limits, and an interpreter that stops answering, read [launcher sessions](docs/launcher.md#sessions).

### Cell timeout

A cell that exceeds `--timeout SECONDS` (default 300) ends the session: the call reports `session ID ended`, the id stops existing, its bindings are gone, and the cell's side effects are unknown. The browser thread survives. Recover in order:

1. Create a new session with `--new-session`.
2. Rebuild the handle with the task's thread name, `Thread("research")`, without calling `open()`.
3. Emit a full observation (the new interpreter has no baseline), then follow [Recovery](#recovery) before repeating any action.

If the call instead reports the interpreter was not stopped, it may still hold the bindings; read [launcher sessions](docs/launcher.md#sessions).

## Browse, observe, decide

Use a unique thread name per task. Surf owns a dedicated Chrome window/profile, separate from the user's main browser. `open()` creates the thread's window when missing; a fresh interpreter continues the task by rebuilding `Thread(name)` without navigating again.

The user watches the Surf window, so clear overlays before working the page. When a snapshot after a page load shows a cookie banner, consent dialog, signup or app-install prompt, or other overlay covering content, dismiss it first and confirm with `wait(gone=...)`:

- Cookie consent: choose among the banner's first-layer buttons: prefer "Reject all", then "Necessary only" or equivalent, else accept.
- Other overlays: click its close or "No thanks" control, or press `Escape`.
- A click failing with `error.code == "intercepted"` names the covering element: dismiss it, then retry.
- Still covering after two dismiss attempts: hide the overlay and its backdrop with `thread.evaluate` (`display: none`; removing nodes can break framework-rendered pages), then undo the page locks it left: `overflow` on `html`/`body`, and `inert` or `aria-hidden` on the main content. A new snapshot should show that content, ready to click.

A step you cannot take, or are not allowed to take, goes to the user: leave the page as it is and follow [Login and human unblock](#login-and-human-unblock).

Inspect the snapshot before choosing targets: use a ref the snapshot printed, so a line `- searchbox "Search" [ref=e12]` is targeted as `@e12` ([target forms](docs/python-api.md#thread)). Batch deterministic actions in one cell until a new observation or human decision is needed:

```python
thread.fill("@e12", "browser skills")  # ref from the observed snapshot
thread.press("Enter")
thread.wait(url="*/search*")  # confirm the effect instead of sleeping
thread.emit(thread.snapshot())
```

Confirm an action's effect with `wait(text)`, `wait(gone=...)` or `wait(url=...)` rather than a fixed sleep. Text conditions match the page's own text, where child elements can join without the space a snapshot name shows: for `option "Cloud Run run.googleapis.com"`, wait for `"Cloud Run"`, one child's text. Read one region by its snapshot ref, `thread.text("@e5")`, and the whole page with `thread.text()`; a CSS selector such as `"main"` matches HTML tags, which apps often replace with ARIA roles. When a call fails, branch on `error.code` ([codes](docs/python-api.md#errors)): `intercepted` names the covering element, `outcome_unknown` means the action may already have happened.

A popup or new tab the page opens, such as a sign-in window, a payment check or a `target=_blank` link, becomes a popup thread: the action that opened it reports a line `opened popup Thread("research/1"): <url>`, and `thread.popups()` lists the open ones, oldest first. Act in it through its own handle, `[login] = thread.popups()`, which raises rather than guess when no popup or several are open; with several, use the name the action announced. `thread` itself stays on its page. A popup that closes itself, as a sign-in window does when it finishes, raises `page_closed` on its handle from then on: treat its result as unknown and check the opener page, for example with `thread.wait(...)`, rather than retrying the closed handle. Act as a human would: an open popup sits in front of its opener, so finish in it, or `close()` its handle if you don't need it, before you act on the opener again. A popup that opened as a tab hides the opener's page, which Chrome then draws at one frame a second, so each click there takes 1 to 2 s longer.

A `confirm` or `prompt` the page asks waits for your answer: the call raises `dialog_open`, whose message quotes the question and names the handle to answer it on. Answer as the user's request implies, with `thread.answer_dialog(accept=True)` or `accept=False` (a prompt also takes `prompt_text`), and ask the user when their request does not settle it. The page then continues from the question, but the call it interrupted may have run only in part: check the page before repeating that call, then go on with the remaining lines. Until you answer, the thread and its popups raise `dialog_open` for every call but `close()`, `focus()`, `is_open()` and `popups()` ([details](docs/python-api.md#threadanswer_dialogaccept--prompt_textnone---str)). Surf dismisses an `alert` itself and reports it, like each page load that ends on an HTTP error (a 401 login wall, a 404), as a line such as `Thread("shop"): navigated to https://shop.example/account: HTTP 401`.

When a feed, list, search result or dashboard loads its data from an API, read that data before scraping the page: `thread.responses()` lists what the page fetched since `open()` with a `shape` preview, and `thread.response_body(key)` returns one body as a Python value to filter in code. Load more by driving the page (scroll, next page, a filter) at its normal pace, then read the new entries. Capture is read-only: let the page make every request, because a request Surf sends itself lacks the page's signed headers and request pattern and exposes the bot. Server-rendered pages fetch nothing; read those with `text()` or snapshots.

Surf paces actions on public sites the way a person would, so a site does not see a burst from one profile: each thread waits 0.4–1 s between its own actions, and `open()` and `back()` on one site start 2–4 s apart across every thread and agent sharing the browser. Pages on `localhost`, IP addresses, `.test` names and `file:` URLs run unpaced. Reads, `wait()` and `evaluate()` never wait. Don't add sleeps of your own to slow down, and don't spread one site over parallel threads to go faster: its loads queue, and an `open()` or `back()` whose turn is more than 20 s away raises `site_busy` without loading. Clicking through a site's pages, such as a "Next" link, is not spaced for you: read each page before the next click, as a person would.

Actions and observations are silent, except the lines reporting popups, dialogs and error pages; print only useful results. `snapshot().text` is complete. `emit(snapshot)` outputs a numbered observation with explicit BEGIN/END boundaries: full text first, then useful diffs; `emit(snapshot, full=True)` forces full output. Multiple emissions appear in order in the same script output, not separate agent turns. End the script when the next action requires a decision. Read [snapshot semantics](docs/python-api.md#snapshot-output) for the format, baselines or custom sinks.

Pass a Python file or `-` for stdin; subsequent arguments reach `sys.argv`. For large text or JavaScript, read files in Python rather than nesting shell quoting:

```bash
python3 "$BROWSER_SKILL/scripts/run.py" /tmp/surf-step.py /tmp/body.txt /tmp/inspect.js
```

### Thread API

Signatures are exact; pass keywords as written, such as `timeout_ms=`.

```python
thread = Thread(name='default')  # bind once per session
thread.open(url, *, timeout_ms=None) -> str  # waits 30 s for the page to load unless given timeout_ms
thread.is_open() -> bool
thread.click(target) -> str  # target: "@ref" from the latest snapshot, or a CSS selector
thread.click_at(x, y) -> str  # viewport CSS pixels read off screenshot(); only for content no ref or selector reaches
thread.fill(target, text) -> str  # on a <select>, picks the option by value or label
thread.upload(target, paths) -> str  # target the <input type=file>, even if hidden; Patchright only
thread.type_text(text) -> str
thread.press(key) -> str
thread.scroll(direction) -> str  # up, down, top, bottom
thread.wait(text=None, *, gone=None, url=None, timeout_ms=None) -> str  # until text shows, gone text hides, url matches
thread.sleep(milliseconds) -> str  # fixed pause; prefer wait()
thread.back() -> str
thread.answer_dialog(accept, *, prompt_text=None) -> str  # answer the confirm or prompt a dialog_open error quoted
thread.text(target=None) -> str
thread.screenshot(path, *, full_page=False) -> str
thread.evaluate(code) -> Any
thread.responses() -> list[dict[str, Any]]  # API responses since open(): key, url, status, shape
thread.response_body(key) -> Any  # parsed JSON or text
thread.snapshot() -> Snapshot
thread.emit(snapshot, *, full=False, sink=None) -> None
thread.popups() -> list[Thread]  # popup threads this thread's page opened, oldest first
thread.close() -> None  # also closes its popup threads
thread.focus() -> None
```

For one method's contract, `Browser` administration and error codes, grep [Python API](docs/python-api.md): each method is a heading holding its signature, such as `grep -n -A3 '^### .*wait(' "$BROWSER_SKILL/docs/python-api.md"`.

## Login and human unblock

Asking the user breaks their concentration, so resolve login yourself when the task allows. When the task implies the user is signed in or authorizes logging in, such as acting on their own account, log in without asking through [1Password](docs/1password-autofill.md). For first-time configuration, read [1Password setup](docs/1password-setup.md).

When 1Password doesn't get you in and the user's normal Chrome already has the site's login, offer to import that site's cookies; on consent, follow [import for one site](docs/cookie-import.md#import-for-one-site). Never import without asking. Google and YouTube are the exception: importing their cookies signs the user's Chrome out of Google, so ask the user to sign in inside the Surf window instead. For other cookie configuration, read [cookie import](docs/cookie-import.md) first.

To hand a step to the user, ask once for everything you need: the user completes the step in the Surf window and confirms when done. Preserve the page and wait for that confirmation, then inspect the page using the same thread. Reopening the URL may destroy completed human work.

For manual login, close Surf automation windows and call `Browser().open_profile(url)`. Close manual Chrome before resuming automation. Bring a window forward with `Thread(name).focus()` only when requested.

## Recovery

After timeout or connection loss, inspect the same named thread before deciding whether to repeat an action: submissions, purchases, or messages may already have taken effect.

For a session cell timeout, recover the session first as [Cell timeout](#cell-timeout) describes.

`is_open()` checks without creating a page, but false can also mean the bridge is unavailable. Reopen only when absence is established and navigation is safe. For a persistently unavailable bridge, use `Browser().stop_bridge()`; the next browser action restarts it. Restarting does not make replay safe.

## Cleanup

Close every thread you opened when its work is complete, including after errors; retain a thread only for an explicit pending human handoff. Thread cleanup stays the caller's job in either mode: a session ending does not close its threads.

```python
from surf_agent import Browser, Thread

Thread("research-42").close()
Browser().close_matching("run-42-*")
```

Use only task-owned cleanup patterns. `close_matching("*")` requires ownership of all remembered threads. For inventory or intentional detachment, consult the [API reference](docs/python-api.md).
