# /// script
# requires-python = ">=3.11"
# dependencies = []
# ///
# This metadata makes `uv run run.py` treat the file as a standalone script: uv
# skips the caller's project and picks an interpreter that satisfies
# requires-python, passing over an older one named by an active virtualenv or
# .python-version. The runtime command below reuses that interpreter, so
# requires-python must match the runtime packages' own.
"""Run ordinary Python with the Surf runtime this skill ships."""

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
import shutil
import sys

USAGE = (
    "Usage: uv run run.py [--with PACKAGES]... [--] FILE|- [script arguments...]\n"
    "       uv run run.py --new-session [--with PACKAGES]... [--name SLUG] [--ttl SECONDS]"
    " [--timeout SECONDS] [--] - [arguments...]\n"
    "       uv run run.py --session ID [--timeout SECONDS] [--] - [arguments...]\n"
    "       uv run run.py --session ID --reset\n"
    "       uv run run.py --kill-session ID\n"
    "       uv run run.py --list-sessions\n"
)

SESSION_COMMAND = ["-m", "surf_agent.session"]
SESSION_MODES = ("--new-session", "--session", "--kill-session", "--list-sessions")
SESSION_VALUES = ("--name", "--ttl", "--timeout")
# uv's spellings; each value goes to uv unchanged, so uv owns the package syntax
# (comma lists, version specifiers, URLs). `--with=VALUE` is accepted as well.
WITH_OPTIONS = ("--with", "-w")

# Read by surf_agent.session so a detached worker re-enters this same dependency
# resolution instead of trusting the temporary environment uv removes on exit.
WORKER_COMMAND_ENV = "SURF_SESSION_WORKER_COMMAND"


PACKAGES = Path(__file__).resolve().parents[1] / "packages"


def dependency_requirement(distribution: str = "surf-agent") -> str | None:
    """The requirement that installs one runtime package from this skill's own copy.

    Other skills load this launcher so that every runtime package comes from the
    same skill revision. The install is not editable: each source version gets its
    own uv environment, so updating the skill never changes a running interpreter.
    """
    package = PACKAGES / distribution
    if not (package / "pyproject.toml").is_file():
        print(
            f"This browser skill is missing its {distribution} runtime at {package}, "
            "so it is not correctly installed; update or reinstall it.",
            file=sys.stderr,
        )
        return None
    # as_uri() percent-encodes spaces and commas, which uv's --with would otherwise split on.
    return f"{distribution} @ {package.as_uri()}"


def uv_python_command(requirements: list[str]) -> list[str] | None:
    """The uv command that runs Python with only these requirements installed.

    It runs plain `python`, which carries no metadata for uv to choose an
    interpreter from, so it reuses the one uv chose for this launcher.
    """
    # `uv run` exports its own path as UV, so a launcher started by a uv that is
    # not on PATH still finds it.
    uv = shutil.which("uv") or os.environ.get("UV")
    if uv is None:
        print("Surf requires uv: https://docs.astral.sh/uv/getting-started/installation/",
              file=sys.stderr)
        return None
    dependencies = [argument for requirement in requirements for argument in ("--with", requirement)]
    return [
        uv, "run", "--no-project", "--no-config", "--isolated", "--python", sys.executable,
        *dependencies, "--", "python",
    ]


@dataclass(frozen=True)
class Invocation:
    session_mode: bool
    python_arguments: list[str]
    with_packages: tuple[str, ...] = ()


def positive_seconds(value: str, option: str) -> float | None:
    try:
        seconds = float(value)
    except ValueError:
        seconds = 0.0
    if not math.isfinite(seconds) or seconds <= 0:
        print(f"{option} expects positive seconds, got {value!r}.", file=sys.stderr)
        return None
    return seconds


def run_request(request: dict) -> list[str]:
    """The runtime command for one request.

    The launcher owns the command-line grammar; the runtime receives a validated
    request, so the two never hold separate copies of the same options.
    """
    return [*SESSION_COMMAND, "run", json.dumps(request)]


def parse_arguments(arguments: list[str]) -> Invocation | None:
    """Parse leading options; everything from FILE|- onward belongs to Python.

    Returns None after reporting why a call cannot be built.
    """
    modes: list[str] = []
    values: dict[str, list[str]] = {}
    with_packages: list[str] = []
    reset = False
    index = 0
    while index < len(arguments):
        option = arguments[index]
        if option.startswith("--with="):
            package = option.removeprefix("--with=")
            if not package:
                print(f"--with expects a value.\n{USAGE}", file=sys.stderr, end="")
                return None
            with_packages.append(package)
            index += 1
            continue
        if option in WITH_OPTIONS:
            if index + 1 >= len(arguments):
                print(f"{option} expects a value.\n{USAGE}", file=sys.stderr, end="")
                return None
            with_packages.append(arguments[index + 1])
            index += 2
            continue
        if not option.startswith("--"):
            break
        if option == "--reset":
            reset = True
            index += 1
            continue
        if option not in SESSION_MODES and option not in SESSION_VALUES:
            break
        if option in SESSION_MODES:
            modes.append(option)
            if option in ("--new-session", "--list-sessions"):
                index += 1
                continue
        if index + 1 >= len(arguments):
            print(f"{option} expects a value.\n{USAGE}", file=sys.stderr, end="")
            return None
        values.setdefault(option, []).append(arguments[index + 1])
        index += 2
    # One `--` ends the launcher's options, as it ends Python's and uv's; any later
    # `--` is the script's own argument.
    if arguments[index:index + 1] == ["--"]:
        index += 1
    rest = arguments[index:]

    repeated = [option for option, seen in values.items() if len(seen) > 1]
    if repeated:
        print(f"{repeated[0]} was given more than once.", file=sys.stderr)
        return None
    if len(modes) > 1:
        print(
            "Pass exactly one of --new-session, --session, --kill-session or --list-sessions.",
            file=sys.stderr,
        )
        return None
    mode = modes[0] if modes else None
    session = (values.get("--session") or [None])[0]
    kill_target = (values.get("--kill-session") or [None])[0]
    timeout = (values.get("--timeout") or [None])[0]
    idle_timeout = (values.get("--ttl") or [None])[0]
    name = (values.get("--name") or [None])[0]
    extras = rest or reset or timeout or idle_timeout or name or with_packages

    if mode == "--kill-session":
        if extras:
            print(f"--kill-session takes only a session id.\n{USAGE}", file=sys.stderr, end="")
            return None
        return Invocation(True, run_request({"op": "kill", "session": kill_target}))
    if mode == "--list-sessions":
        if extras:
            print(f"--list-sessions takes no other options.\n{USAGE}", file=sys.stderr, end="")
            return None
        return Invocation(True, run_request({"op": "list"}))
    if mode is None:
        if reset or timeout or idle_timeout or name:
            print(
                "--reset, --ttl, --name and --timeout require --new-session or --session.",
                file=sys.stderr,
            )
            return None
        if not rest:
            print(USAGE, file=sys.stderr, end="")
            return None
        # Python's own `--` stops its option parsing, so the script keeps its own
        # arguments exactly as an ordinary Python run would receive them.
        return Invocation(False, ["--", *rest], tuple(with_packages))
    if with_packages and mode != "--new-session":
        # The interpreter already exists, so it could not import them.
        print(
            "--with applies when an interpreter is created: a session keeps the packages "
            "it was created with, so pass them to --new-session.",
            file=sys.stderr,
        )
        return None

    timeout_value = None
    if timeout is not None:
        timeout_value = positive_seconds(timeout, "--timeout")
        if timeout_value is None:
            return None
    idle_timeout_value = None
    if idle_timeout is not None:
        if mode != "--new-session":
            print("--ttl applies when a session is created.", file=sys.stderr)
            return None
        idle_timeout_value = positive_seconds(idle_timeout, "--ttl")
        if idle_timeout_value is None:
            return None
    if name is not None and mode != "--new-session":
        print("--name applies when a session is created.", file=sys.stderr)
        return None
    if mode == "--session" and reset:
        if rest or timeout is not None:
            print("--reset discards bindings and takes no source or timeout.", file=sys.stderr)
            return None
        return Invocation(True, run_request({"op": "reset", "session": session}))
    if not rest or rest[0] != "-":
        flags = "--new-session" if mode == "--new-session" else f"--session {session}"
        source = rest[0] if rest else None
        if source is not None and not source.startswith("-"):
            # Spell the redirect with the caller's own flags: re-authoring the file
            # as a heredoc is what a caller does instead when the refusal only says
            # that cells come from stdin.
            hint = (
                f"send it as `{flags} - < {source}`, or drop the session option to run "
                f"it as an ordinary script"
            )
        else:
            hint = f"pass '-' as the source, e.g. `{flags} -`"
        print(f"A session cell comes from stdin: {hint}.", file=sys.stderr)
        return None
    request = {
        "op": "cell",
        "mode": "new" if mode == "--new-session" else "reuse",
        "argv": rest,
    }
    if mode == "--new-session":
        if name is not None:
            request["name"] = name
        if idle_timeout_value is not None:
            request["ttl"] = idle_timeout_value
    else:
        request["session"] = session
    if timeout_value is not None:
        request["timeout"] = timeout_value
    return Invocation(True, run_request(request), tuple(with_packages))


def main():
    invocation = parse_arguments(sys.argv[1:])
    if invocation is None:
        return 2

    dependency = dependency_requirement()
    if dependency is None:
        return 2
    uv_command = uv_python_command([dependency, *invocation.with_packages])
    if uv_command is None:
        return 127
    environment = dict(os.environ)
    if invocation.session_mode:
        environment[WORKER_COMMAND_ENV] = json.dumps(
            [*uv_command, *SESSION_COMMAND, "worker"]
        )
    # Execute Python directly: uv must not reinterpret script metadata or change
    # ordinary Python's stdin, sibling imports, arguments, or exception behavior.
    os.execve(uv_command[0], [*uv_command, *invocation.python_arguments], environment)


if __name__ == "__main__":
    raise SystemExit(main())
