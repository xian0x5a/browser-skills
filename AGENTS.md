# browser-skills — notes for agents

The browser skill ships both runtime packages under `skills/browser/packages/`, and its launcher installs them through uv's build cache, which rebuilds a package only when a file matched by its `[tool.uv] cache-keys` changes. Add package data other than `.py` files to those keys, or launches keep running the previous build.

## Live Google checks

Google challenges the Surf profile when searches arrive in bursts (about 60 page loads within minutes triggered a captcha), which blocks every search until a human solves it.

- Verify live with as few searches as possible, run one at a time: the live smoke test (`SURF_GOOGLE_SEARCH_LIVE=1`) or a single CLI search; Surf's per-site pacing spaces its page loads.
- Do not loop over queries or reload pages in bulk to probe or benchmark; measure against DOM fixtures instead, or capture a live page once and run all comparisons on that same load.
