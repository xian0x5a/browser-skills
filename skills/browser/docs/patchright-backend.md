# Browser runtime

Read this for startup failures, profile/port overrides, or shutdown behavior. Surf drives a persistent Chrome-channel profile through Patchright and a local bridge.

## Setup

Install Google Chrome where Patchright's `chrome` channel finds it (its standard install location). Automation always launches that channel; `SURF_AGENT_CHROME_BIN` only changes the executable `Browser().open_profile()` starts, and it must be the same Chrome so both use one profile format. For Python dependency failures, read [launcher setup](launcher.md).

## Runtime data

- Storage: `config.json` (including [cookie import](cookie-import.md) settings) lives in the platform config directory, locks and search state in the state directory, and the profile in the data directory under `profiles/chrome/`. On Linux these follow `XDG_CONFIG_HOME`, `XDG_STATE_HOME` and `XDG_DATA_HOME`, so overriding `HOME` alone moves nothing while those are set.
- Cache: Chrome's HTTP cache and Code Cache for the profile live in the platform cache directory under `profiles/chrome/` (`~/.cache/surf-agent` on Linux, `~/Library/Caches/surf-agent` on macOS) and may be deleted at any time. Chrome's on-device AI model (Gemini Nano, about 4 GB) is disabled so it is not downloaded into the profile. A profile from before this change keeps its old `OptGuideOnDeviceModel`, `Default/Cache` and `Default/Code Cache`; delete them by hand while the bridge is stopped.
- `SURF_AGENT_HOME`: one directory that replaces all three, so config, state and the profile (`$SURF_AGENT_HOME/profiles/chrome`) move together, with the cache in `$SURF_AGENT_HOME/cache`. A new location starts with an empty profile and without the user's cookie-import config.
- `SURF_AGENT_PROFILE_DIR`: overrides the profile. Its cache stays inside it, as Chrome lays it out.
- `SURF_AGENT_PORT`: bridge port, default `9346`.
- `SURF_AGENT_APP_ID`: Wayland app-id and X11 WM_CLASS of Surf's Chrome windows, default `surf-agent`.

Inspect actual settings with `Browser().profile()`.

## Browser behavior

Parallel agents share one bridge, each in its own thread. Calls on different threads run concurrently; calls on one thread run in order. A call runs to completion even if its client times out, so a wedged call (such as script on a frozen page) blocks its own thread until `Browser().stop_bridge()` stops the bridge. Do not start a private bridge (`SURF_AGENT_HOME`, `SURF_AGENT_PORT`) for parallel work; it starts without the user's logins and cookie import.

The bridge serves HTTP with uvicorn on the same event loop as Patchright's async API, with a persistent Chrome context without a fixed viewport. Color-scheme emulation is reset so pages follow the desktop theme. Before each launch the bridge clears the zoom saved in the profile (default and per-site): under any zoom but 100%, screenshots show only part of the viewport, or nothing once scrolled, and Chrome has no supported command to reset zoom. Surf also removes Chrome's record of the last session before every launch, including `Browser().open_profile()`: the profile can inherit "Continue where you left off" from the signed-in account, which would restore the previous launch's tabs into the first thread's window. Surf closes tabs Chrome restores, but only once that window has opened, by when they may have loaded their pages, Google searches included. Chrome restores tabs only into a window it opens after having none, at launch or after a human closes every Surf window, so Surf closes other tabs only then: popups and other tabs a thread's page opens, and tabs a human opens, stay open while other threads come and go. A thread's popups and tabs, and the ones they open in turn, close when Surf closes or replaces the thread's page, including ones still loading or opened while that page closes, and after a human has closed the page. Surf records which tab opened which as Chrome announces each tab, because Chrome forgets a tab's opener once the opener closes. The application identifier uses `--name=<app_id>` so Chromium does not mistake it for a page target.

Response capture (`thread.responses()`) listens on the browser context, so a thread window's first load is captured even though the window is created through raw CDP. Bodies stay in bridge memory, capped per page, are cleared on `open()` and bridge stop, and are released after the page closes. It adds no detection surface: Patchright already enables the CDP `Network` domain on every page, and reading a body is a browser-side call page scripts cannot observe.

Chrome-extension behavior depends on the installed browser and profile; verify [1Password setup](1password-setup.md) with a live check rather than assuming extension compatibility.

Every launch Surf makes, automated or `Browser().open_profile()`, passes `--disable-sync` and `--allow-browser-signin=false`: the profile exchanges no extensions, settings, passwords or history with a Google account, and signing in to Google in the Surf window signs in on the web only; Chrome itself stays signed out. What an earlier sync brought in stays until removed by hand.

## Cookies and shutdown

[Cookie import](cookie-import.md) refreshes configured login state only before starting an inactive profile. Patchright excludes its `--password-store=basic` and `--use-mock-keychain` defaults so imported cookies decrypt with Chrome's real OS password store (Linux) or Keychain (macOS).

Chrome starts without a window and every thread window opens in the background, which keeps focus on the user's app on macOS. On Linux the compositor decides, and only the user's window rule for app-id `surf-agent` keeps focus there; a Surf started with another `SURF_AGENT_APP_ID` escapes that rule and takes focus. `Thread(name).focus()` raises a window on request. Thread windows still render while out of view because Patchright emulates focus on every page; Surf never sets Patchright's `focus_control` option, which would turn that off.

Closing the final user-visible page requests bridge shutdown after the close response; background workers do not count. Chrome may independently close the persistent context, causing the bridge to exit. Subsequent startup repeats lifecycle checks. Handle interrupted actions through the [recovery workflow](../SKILL.md#recovery).
