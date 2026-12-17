---
status: accepted
---

# Run the launchers under `uv run` and reuse its interpreter

The launchers were started as `python3 run.py`, and the runtime command each one built pinned `--python 3.11`. That made the system `python3` a second prerequisite: one older than 3.10 crashed while parsing the launcher, such as the 3.9 that Apple's Command Line Tools ship. Both launchers now carry inline script metadata (PEP 723) with `requires-python = ">=3.11"` and run as `uv run run.py`. uv picks their interpreter the way it does for any script: one that satisfies `requires-python`, passing over an older one named by an active virtualenv or `.python-version`, and honouring `UV_PYTHON`. The runtime command then passes that interpreter (`sys.executable`) to its own `uv run --python`, so the user's code runs on it too.

## Considered options

- **Hand the launcher's interpreter to the runtime command.** Chosen. The Python version is declared once per launcher, uv chooses it, and an old virtualenv in the caller's shell cannot leak in.
- **Keep `python3 run.py`.** Rejected: it keeps the extra prerequisite and differs from the `uv run` convention of the author's other skill runners. `uv run` adds about 3 ms.
- **Keep the `--python 3.11` pin in the runtime command.** Rejected: it overrides `UV_PYTHON` on every call. Its remaining benefit, running exactly the version the tests use, is traded for uv's choice, as in the author's other skill runners.
- **Drop `--python` from the runtime command.** Rejected: that command runs plain `python`, which carries no `requires-python` for uv to choose by. With a Python 3.9 virtualenv active, uv picked 3.9 and `surf-agent` failed to resolve.

## Consequences

- Each launcher's `requires-python` must match the runtime packages' own, because the runtime runs on the interpreter the header selects.
- The runtime runs on whichever suitable Python uv picks, which varies by machine and, through uv's cached script environment, stays with the first run's pick. The development environment tests on 3.11.
- The launcher's own `uv run` reads uv configuration like any script run, so a project's `required-version` can stop it; the runtime command keeps `--no-config`.
- A `UV_PYTHON` older than 3.11 still wins; uv warns that it is incompatible with the script's requirement, and the launcher then fails.
