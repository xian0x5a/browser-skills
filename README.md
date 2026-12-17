# browser-skills

Pi package for agent browser automation:

- `browser`: Python browser control through an agent-owned page/window.
- `google-search`: compact structured results from rendered Google Search.

## Install skills

```bash
pi install git:github.com/xian0x5a/browser-skills
```

## Browser skill workflow

The browser skill launches ordinary Python files or stdin through `skills/browser/scripts/run.py`. Each ordinary call starts a fresh interpreter; `--new-session` creates a session interpreter whose id later calls pass back with `--session ID`, with an idle timeout and `--kill-session`/`--list-sessions` for control. The dedicated browser and named threads survive either way. The Surf action CLI is removed. See [browser skill](skills/browser/SKILL.md) for the execution workflow and [Python API](docs/surf-python-api.md) for the interface.

Supported platforms: Linux and macOS. Windows is unsupported.

The launcher runs under `uv run`, which picks Python 3.11 or newer and supplies `surf-agent`, which includes Patchright. Google Chrome must be installed separately. Camoufox is not supported.

The browser skill ships its runtime under `skills/browser/packages/`, and the launcher installs it from there. Update the skill to receive runtime updates; no separate Surf runtime installation is needed. Set `BROWSER_SKILL` to the absolute directory containing the installed browser `SKILL.md`, then validate setup:

```bash
uv run "$BROWSER_SKILL/scripts/run.py" - <<'PY'
from surf_agent import Browser

browser = Browser()
browser.setup()
print(browser.profile())
PY
```

## Google Search CLI

Google Search runs through `skills/google-search/scripts/run.py`, which installs its package from the browser skill's `packages/`; install and update both skills together. See [setup](skills/google-search/docs/cli.md#setup).

```bash
uv run "$GOOGLE_SEARCH_SKILL/scripts/run.py" "latest Patchright documentation"
```

Follow the [Google Search skill](skills/google-search/SKILL.md) for retrieval and human handoff. Consult its [CLI reference](skills/google-search/docs/cli.md#request-and-output) for pagination, result eligibility, output fields and errors.

## Profiles and login

Surf uses a dedicated Chrome profile, separate from the user's main tabs. For manual login, extension setup, or existing Chrome cookie access, use the [browser skill](skills/browser/SKILL.md) and [cookie setup](skills/browser/docs/cookie-import.md).

Cookie import requires explicit scope consent and an inactive, verifiably owned destination. It refreshes changed sources before startup, not on a timer. Source Chrome may remain open. Same Chrome family, OS user, and encryption metadata are required. Imports upsert unexpired cookies without propagating source deletions; disabling imports does not remove already imported cookies.

To set up cookie import yourself, add `cookie_source` to Surf's `config.json` (`~/.config/surf-agent/` on Linux, `~/Library/Application Support/surf-agent/` on macOS):

```json
{
  "cookie_source": {
    "root": "/home/you/.config/google-chrome",
    "profile": "Default",
    "family": "chrome",
    "scope": {"domains": ["github.com"]}
  }
}
```

- `root` is the absolute path of Chrome's user-data directory (`/Users/you/Library/Application Support/Google/Chrome` on macOS); `profile` names a profile inside it.
- `family` is `chrome`, `chromium`, `brave` or `edge`, and must match Surf's browser.
- `scope` holds either a domain list or `{"all_domains": true}`, not both. `"exclude_domains": [...]` keeps domains and their subdomains out of either form.
- Google sign-in cookies (`google.<any suffix>`, `youtube.com`) are never imported unless the scope sets `"exclude_google": false`: importing them signs your normal Chrome out of Google ([why](skills/browser/docs/cookie-import.md#google-sign-in-is-never-imported-by-default)).

## Window rules

Surf asks Chrome to open every window in the background, which keeps focus on your app on macOS. On Linux the compositor or window manager decides instead: niri, for one, focuses a new window that opens on the active workspace, whatever Chrome asks. There, only a window rule matching app-id / WM_CLASS `surf-agent` (set `SURF_AGENT_APP_ID` to change it) keeps Surf from taking focus. For niri:

```kdl
window-rule {
    // A prefix, so variants such as surf-agent-research match too.
    match app-id="^surf-agent"
    open-focused false
}
```

## Develop

```bash
uv run pytest
uv run ruff check skills tests benchmarks
```

Skill payloads live under `skills/<skill>/`. Both Python packages ship inside the browser skill under `skills/browser/packages/<dist-name>/`, with their tests in `tests/<dist-name>/`. The launchers install the packages beside them, so running a checkout's `skills/<skill>/scripts/run.py` exercises the working tree; [ADR 0015](docs/adr/0015-ship-the-runtime-inside-the-browser-skill.md) explains the layout.

Projects import the same `surf_agent` package directly, without the launcher: `uv add "surf-agent @ git+https://github.com/xian0x5a/browser-skills.git@<commit>#subdirectory=skills/browser/packages/surf-agent"`, or the package directory of a local checkout during development.

### Documentation boundaries

- `skills/<skill>/SKILL.md`: the agent's operating workflow—when to use it, minimal execution examples, decisions, safety rules and completion/cleanup. Link to details at the point they become relevant.
- `skills/<skill>/docs/`: shipped, on-demand references and specialized procedures. Each document states when to read it; it owns its detailed contracts or procedure rather than repeating the main workflow. These files are not separate skills.
- Root `docs/`: project architecture, research and validation. Link to shipped skill references instead of duplicating them; installed skill docs must not depend on files outside the skill payload.

## Installed acceptance

Build a skill archive (`npm pack --pack-destination /tmp/surf-release`), then extract it outside this checkout. With Chrome available, run:

```bash
BROWSER_INSTALLED_SKILL=/tmp/surf-release/package/skills/browser \
SURF_TEST_LIVE_PATCHRIGHT=1 \
uv run pytest tests/test_installed_workflow.py tests/surf-agent/test_patchright_navigation.py \
  tests/surf-agent/test_patchright_network_capture.py
```

The acceptance test uses isolated temporary profiles and a local website. It checks separate file/stdin invocations, browser reattachment, exact input, observations, navigation, persistent session retention, interpreter replacement with the browser preserved, and cleanup. Ordinary project imports and launcher failure/argument contracts are covered by `tests/test_skill_launcher.py`.
