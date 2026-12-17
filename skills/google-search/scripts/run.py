# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
# The browser launcher's header explains this metadata; its runtime command reuses
# this interpreter, so requires-python must match the runtime packages' own.
"""Run the Google Search CLI with the runtime shipped in the sibling browser skill."""

import importlib.util
import os
from pathlib import Path
import sys

# The browser skill ships both runtime packages, so asking its launcher for both keeps
# them at one revision: they drive the same browser and state without a version handshake.
SURF_LAUNCHER = Path(__file__).resolve().parents[2] / "browser" / "scripts" / "run.py"


def load_surf_launcher():
    if not SURF_LAUNCHER.is_file():
        print(f"Google Search requires the browser skill installed beside it at "
              f"{SURF_LAUNCHER.parents[1]}.", file=sys.stderr)
        return None
    specification = importlib.util.spec_from_file_location("surf_launcher", SURF_LAUNCHER)
    launcher = importlib.util.module_from_spec(specification)
    # The source loader would cache bytecode in the browser skill's scripts/__pycache__,
    # leaving files the skill never shipped in another skill's directory. It stays set
    # because this process only loads the launcher before it execs uv.
    sys.dont_write_bytecode = True
    specification.loader.exec_module(launcher)
    return launcher


def main():
    surf = load_surf_launcher()
    if surf is None:
        return 2
    requirements = [
        surf.dependency_requirement(),
        surf.dependency_requirement("surf-google-search"),
    ]
    if None in requirements:
        return 2
    uv_command = surf.uv_python_command(requirements)
    if uv_command is None:
        return 127
    # -P keeps the caller's working directory off sys.path, so a same-named local
    # module cannot shadow the installed package.
    os.execv(uv_command[0], [*uv_command, "-P", "-m", "surf_google_search", *sys.argv[1:]])


if __name__ == "__main__":
    raise SystemExit(main())
