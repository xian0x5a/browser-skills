---
status: done
---

# Ship the runtime inside the browser skill

## Goal

The browser skill carries the source of both runtime packages (`surf-agent`, `surf-google-search`) and its launcher installs them from that directory, replacing the commit pin (`skills/browser/runtime-revision`) and the `git+https://...#subdirectory=packages/<dist>` requirement.

## Intention

The pin made every runtime change a two-commit ritual (54 pin commits so far): commit the runtime, commit its SHA into the pin, push both before anyone can install it. Local runtime testing needed a built wheel and `SURF_AGENT_DEPENDENCY`. Download cost was never the issue: uv serves a pinned commit from its cache, even `--offline`. With the source in the skill, the skill and its runtime ship as one tree, so they cannot disagree, and a checkout runs its own launcher directly.

## Scope & constraints

- Layout: `skills/browser/packages/surf-agent/` and `skills/browser/packages/surf-google-search/`, each holding only `pyproject.toml` and `src/`. Tests move to `tests/surf-agent/` and `tests/surf-google-search/`, out of the installed payload.
- Both packages live in the browser skill, so they always come from one revision with nothing to bump. The google-search launcher keeps loading the browser launcher and asks it for both requirements.
- Install stays non-editable (`uv run --with "<dist> @ file:///...">`). Each content version gets its own immutable uv environment, so a skill update never changes code under a running interpreter; an editable install would, through the package's lazy imports.
- Each package declares `[tool.uv] cache-keys` over `pyproject.toml` and `src/**/*.py`. Without it uv rebuilds a local directory only when `pyproject.toml` changes and silently runs stale code after a source edit or a `git pull`.
- Removed outright, no compatibility path: `runtime-revision`, `REPOSITORY`, `SURF_AGENT_DEPENDENCY`, `SURF_GOOGLE_SEARCH_DEPENDENCY`, the wheel-based local validation procedure, and the pin rules in `AGENTS.md`.
- No live Google searches are needed; launcher checks use `--help` or plain imports.

## Work plan

1. `git mv` the packages and tests; fix the one test that derives the package directory from its own location (`test_runtime.py`, `parents[1]`).
2. Root config: workspace members, pytest `pythonpath`, `uv.lock`; `package.json` `files` negations for caches (the root `.npmignore` cannot exclude files that `files` includes, so `__pycache__` already ships today), and delete `.npmignore` entries that no longer apply.
3. Launcher: `dependency_requirement(distribution)` returns the package's `file://` URI and fails with a reinstall message when the package directory lacks `pyproject.toml`. Google-search launcher drops its override.
4. Docs: `AGENTS.md`, `README.md`, both `SKILL.md`s, `launcher.md`, `cli.md`, path mentions in ADRs 0003/0005/0011 and `benchmarks/README.md`; new ADR for this decision.
5. Tests (independent agent): launcher and distribution contracts for the new layout, plus a regression test that a source edit reaches the next launch.
6. Independent review, then PR.

## Validation

- `uv run pytest` (full suite: the move touches every test path), `uv run ruff check skills tests benchmarks`.
- Launch both skills from the checkout: browser `run.py -` importing `surf_agent` from the uv cache; google-search `run.py --help`.
- `npm pack --dry-run` lists the package sources and no caches.

## Progress

- [x] Design agreed with the owner and a second opinion (Gemini Neon).
- [x] Steps 1–4: packages and tests moved, config, launchers and docs updated, ADR 0015 added. Both launchers run from the checkout. Full suite: 475 passed; the remaining failures are the launcher and distribution tests written for the pin, which step 5 replaces.
- [x] Step 5: launcher, google-search launcher and distribution tests rewritten by an independent agent (Sonnet), plus a regression test that a source edit reaches the next launch; it fails with the cache-keys block removed.
- [x] Step 6: independent review (Gemini Neon) found no important defects; its four stale-wording nits are fixed.

## Surprises & discoveries

- uv reuses a cached build of a local directory until `pyproject.toml` changes (measured, uv 0.13.9); `tool.uv.cache-keys` in the package's own pyproject is honored even under `--no-config`, and also through a `file://` URI with a space in the path.
- Cache-key globs cost nothing measurable: 14 ms warm launch with or without them at 28 files, 16 ms at 1,528.
- A delete-only change is not detected: uv keys on the newest timestamp among matched files, so a deleted module stays importable from the cached build until another matched file changes. Harmless, since nothing imports a deleted module.
- `Path.as_uri()` already percent-encodes commas and spaces, so `uv --with` cannot split the requirement.

## Decisions

- Both packages in the browser skill. Rejected: `surf-google-search` in its own skill with a version constraint on `surf-agent`, bumped on breaking changes. `surf-google-search` imports `surf_agent` internals, and a bump that can be forgotten is the pin ritual again.
- Glob cache keys. Rejected: a hand-bumped version (forgetting it runs stale code silently, and every edit needs one) and a recorded content hash (needs a hook; uncommitted edits and fresh clones go stale; uv's built-in git-commit key needs a `.git` the installed skill lacks).
- Non-editable install. Rejected: editable, because lazy imports in `surf_agent/__init__.py` would load new modules beside old ones in a session that spans a skill update.
- One-time cutover accepted: an old google-search launcher beside a new browser launcher fails, since it passes the removed `override_variable`. Updating both skills together avoids it.

## Outcomes & retrospective

The browser skill now ships both runtime packages and installs them from its own `packages/`; the pin, the git requirement and both wheel overrides are gone, so a runtime change ships with the commit that makes it. Full suite: 506 passed, 169 skipped (live). Both launchers and a session create, reuse and kill cycle ran from the checkout; no live Google search was needed. The decision and its consequences live in ADR 0015.

Not covered by a test: the `cache-keys` block in `surf-google-search`. The regression test exercises the mechanism through `surf-agent`; the two blocks are identical.

The first grep for leftovers matched pin wording but missed "release gate" and "release pin"; review caught them. Search for the concept's synonyms, not only its name, when retiring one.
