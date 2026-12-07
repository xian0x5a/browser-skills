---
status: accepted
---

# Ship the runtime inside the browser skill

Both runtime packages, `surf-agent` and `surf-google-search`, live in the browser skill under `skills/browser/packages/`, and the launchers install them from there with `uv run --with "<dist> @ file:///..."`. This replaces the commit pin (`skills/browser/runtime-revision`) and the `git+https://...#subdirectory=packages/<dist>` requirement it selected. The pin made every runtime change a two-commit release: commit the runtime, commit its SHA into the pin, and push both before the change could be installed. That happened 54 times. Testing a change locally needed a built wheel passed through `SURF_AGENT_DEPENDENCY`. Download cost was never the reason: uv serves an installed pin from its cache, even offline.

## Considered options

- **Both packages in the browser skill.** Chosen. The skill and its runtime ship as one tree, so they cannot disagree, and both packages always come from one revision, as they did under the pin. The Google Search launcher already loads the browser launcher and requires the browser skill beside it.
- **`surf-google-search` in its own skill, with a version constraint on `surf-agent` bumped on breaking changes.** Rejected: `surf-google-search` imports `surf_agent` internals, so updating only one skill could pair incompatible versions, and a bump that can be forgotten is the pin's ritual again.
- **Keep the pin.** Rejected for the release ritual above.

## Consequences

- The install is not editable. Each source version gets its own uv environment, so a skill update never changes code under a running interpreter. An editable install would: `surf_agent/__init__.py` imports modules lazily, so a session spanning an update could load new modules beside old ones.
- uv rebuilds a local directory only when a cache key changes, and by default the only key is `pyproject.toml`, so a source edit or `git pull` would keep running stale code. Each package therefore declares `[tool.uv] cache-keys` over `pyproject.toml` and `src/**/*.py`, which costs about 2 ms at 1,500 files. Package data in other file types must be added to the keys. A delete-only change goes unnoticed, because uv keys on the newest matched timestamp; that only leaves the deleted module importable.
- A checkout's launchers run its working tree, so local development needs no wheel or override.
- Tests live in `tests/<dist-name>/`, outside the installed payload, and `package.json` excludes caches from the npm archive.
- Projects that install `surf-agent` from Git use `#subdirectory=skills/browser/packages/surf-agent` from this change on; older commits keep the old path.
- An old Google Search launcher beside a new browser launcher fails once, because it passes an argument that no longer exists. Updating both skills together avoids it.
