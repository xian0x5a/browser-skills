from __future__ import annotations

from pathlib import Path

DEFAULT_THREAD = "default"
# Popup threads are named <thread>/<n>; only Surf creates them (docs/adr/0012).
POPUP_THREAD_SEPARATOR = "/"
DEFAULT_COMMAND_TIMEOUT_S = 15.0
PATCHRIGHT_BACKEND = "patchright"
DEFAULT_PATCHRIGHT_PORT = "9346"
DEFAULT_PATCHRIGHT_APP_ID = "surf-agent"
# Patchright always launches the Chrome channel, so the destination profile is Chrome's.
PATCHRIGHT_BROWSER_FAMILY = "chrome"
# Surf launches Chrome without --profile-directory, so it uses Chrome's default profile.
CHROME_PROFILE_DIRECTORY = "Default"
SURF_AGENT_WINDOW_TITLE = "Surf Agent"
CHROME_NEW_WINDOW_TIMEOUT_S = 10.0
SNAPSHOT_DIFF_MAX_RATIO = 0.50
SNAPSHOT_DIFF_MIN_SAVED_CHARS = 250
SNAPSHOT_DIFF_MAX_HUNKS = 8
# Matches the former fixed text-wait timeout so `wait("text")` keeps its behavior.
DEFAULT_WAIT_TIMEOUT_MS = 10_000
# How long a call that navigates, such as open() or back(), waits for its page to reach
# DOMContentLoaded unless open() is given its own timeout: Playwright's default navigation
# timeout. It exceeds the transport timeout, so the client waits that much longer for these
# calls, and a stalled page ends in action_timeout instead of outcome_unknown (issue #103).
PAGE_LOAD_TIMEOUT_MS = 30_000
# Calls the bridge paces on public sites (backends/patchright/pacing.py): ones a person
# makes, each held to its thread's gap, at most a second, which the base transport timeout
# absorbs. Reads, waits and lifecycle calls run at once.
PACED_COMMANDS = frozenset({"new", "open", "back", "click", "click-at", "fill", "upload", "type", "press", "scroll"})
# Paced calls that load a page, so they also wait for their site's turn.
PAGE_LOADING_COMMANDS = frozenset({"new", "open", "back"})
# Longest a page load waits for its site's turn; a longer one fails with site_busy before
# it loads. The client adds it to these calls' transport timeout, so a load waiting its
# turn never reads as outcome_unknown.
MAX_PACING_WAIT_S = 20.0
# Search order for the default browser: Linux executable names on PATH, then the
# macOS app bundles, system-wide before per-user.
_MACOS_CHROME_BUNDLE = "Google Chrome.app/Contents/MacOS/Google Chrome"
CHROME_EXECUTABLE_CANDIDATES = (
    "google-chrome",
    "google-chrome-stable",
    "chromium",
    "chromium-browser",
    "brave-browser",
    "microsoft-edge",
    f"/Applications/{_MACOS_CHROME_BUNDLE}",
    str(Path.home() / "Applications" / _MACOS_CHROME_BUNDLE),
)
