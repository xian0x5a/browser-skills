---
status: done
---

# Import cookies only when the browser is idle (issue #86)

## Goal

`Browser().import_cookies_for(domain)` must never close a page someone is using. It stops Surf's browser to import, and today that can close a thread another agent opened a moment earlier, or a tab a person opened in Surf's window.

## Intention

`import_cookies_for` checks the open threads, writes the new domain into the cookie scope, then calls `stop_bridge()`, which stops the browser unconditionally (`browser.py`, `import_cookies_for`). Three gaps follow:

- A thread opened between the check and the stop is closed without warning.
- The check counts only threads, the bridge's `list`, so a tab a person opened in Surf's window, or a popup still loading, is closed too.
- The scope is written before the stop, so a refused or failed stop still leaves the domain in the scope, imported later or never, depending on whether the source database changed by the next launch.

Agents now import on their own, without the consent prompt that used to give the user a chance to say no, so the race is more exposed than when the issue was filed.

## Contract

- `import_cookies_for` stops Surf's browser only when that loses nothing: no thread, no tab in Surf's window (a person's tab or a popup still loading included), and no call in flight. Otherwise it raises `SurfAgentError`, saying what is open, and changes nothing: the browser keeps running and the cookie scope stays as it was.
- The bridge decides and starts stopping in one step, so nothing can open in between. A call that reaches the bridge after that gets the usual restart answer, waits for the import, and then starts the browser with the imported cookies.
- The scope is written, and the import runs, only after the browser stopped, while the lifecycle lock is held.
- With no bridge running, the import proceeds as before; a Chrome that still uses Surf's profile, such as an `open_profile()` window, makes it fail as before ("destination Surf browser profile is active").
- `stop_bridge()` stays the forced stop.

## Design

- **Bridge command `stop-if-idle`** (`PatchrightRuntime.call_async`, handled before the call counts as in flight, as `stop` is). It refuses while `_is_busy()` (calls in flight or pages Patchright reports), asks Chrome for its tabs (`_chrome_lists_tabs`, which also sees tabs still loading), checks `_is_busy()` again since calls may have arrived during that round trip, and then sets `_stopping` with no `await` between the last check and the flag, and stops. The refusal is an error naming the open threads, the count of other tabs and whether a call is running.
- **Backend `bridge_stop_if_idle()`** (`PatchrightBackend`): sends `stop-if-idle` only if a bridge is running, then waits until it has stopped. No process killing: a bridge that does not answer is reported, not killed.
- **Lifecycle lock re-entrant per thread across coordinators** (`ChromeLifecycleCoordinator.locked`). Each `SurfAgent` builds its own coordinator; a second `flock()` of the same file in one process waits on the first forever, so the held depth moves from the instance to a module-level `threading.local`, keyed by lock file.
- **`Browser.import_cookies_for`**: validate the domain as today; then, holding `SurfAgent().lifecycle.locked()`: `bridge_stop_if_idle()` (its refusal becomes "close every thread, and every tab in Surf's window, before importing cookies: …"), then the scope update, then `import_cookies()`, whose new `SurfAgent` reads the new scope and re-enters the lock. The client-side thread check goes: the bridge's check supersedes it.

Concrete failure case: another agent calls `open()` while `stop-if-idle` waits for Chrome's tab list. Its call counts as in flight, so the re-check refuses and the import raises; the agent's thread lives. If it calls after `_stopping` is set, it gets `CONTEXT_RESTART_REQUIRED`, waits for the bridge to exit, and its relaunch blocks in `launch_guard` on the lifecycle lock until the import finishes.

## Work plan

1. An independent agent writes the regression tests before the fix: live bridge tests for `stop-if-idle`, unit tests for `import_cookies_for` and the lock.
2. Implement the bridge command, the backend method, the lock change and `import_cookies_for`.
3. Update `skills/browser/docs/cookie-import.md` and `skills/browser/docs/python-api.md`.
4. Independent review, full suite with live tests, runtime pin, PR.

## Validation

- `SURF_TEST_LIVE_PATCHRIGHT=1 uv run pytest packages` passes, including the new tests, and the new tests fail on the code before the fix.
- Live: `stop-if-idle` refuses with an open thread, with a tab no thread holds, and with a call in flight, and leaves the browser usable; it stops a bridge with nothing open.
- Unit: a refused stop leaves the cookie scope unchanged and runs no import; the scope is written after the stop; another thread's `launch_guard` waits until the import is done.

## Progress

- [x] Regression tests: an independent agent wrote 11; 10 failed on the old code, and the 11th (another thread waits) holds there already but could not run, as the nested lock hung first.
- [x] Implementation
- [x] Docs
- [x] Review: four findings fixed with regression tests written first (a failed import kept the extended scope; two imports at once dropped a domain; any stop error read as a refusal; lock keys by path spelling), plus a stop already under way now waited for. A client call that meets a bridge just as it exits is a separate, older race: issue #106.
- [x] Suite, pin, PR: #107, stacked on #105.

## Surprises & Discoveries

- A tab opened through CDP `Target.createTarget` is one Chrome lists but Patchright never reports as a page, so only Chrome's tab list catches it; the refusal counts tabs from that list, not from Patchright's pages.
- A bridge with nothing open stops by itself after its last thread closes, so `stop-if-idle` mostly meets either a bridge in use or none; it stops a bridge only in the moment before that idle stop, or before its browser first launches.

## Decisions

- The refusal carries its own error code, `browser_in_use`: agents branch on codes, and other bridge failures, such as an older bridge that lacks the command, must not read as "close your threads".
- A failed import restores `config.json` as it was, rather than building the importer from an unsaved scope: the scope is saved through the same validation as `set_cookie_source`.

- Refuse rather than wait for the browser to become idle: an import is the agent's choice, and the agent can close its threads and retry, while a wait could outlast a person's open tab indefinitely.

## Outcomes & Retrospective

`import_cookies_for` now closes nothing: the bridge refuses with `browser_in_use` while a thread, a tab or a call is open, and the lock spans stop, scope update and import. Left as is: an import that fails after Surf's cookie database was written still rolls the scope back, so that domain's cookies are imported once but left out of later refreshes.
