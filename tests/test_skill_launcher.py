"""Process-level contracts for the independently installed browser skill."""

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import time
import zipfile

import pytest

from surf_agent.processes import iter_process_args


ROOT = Path(__file__).resolve().parents[1]
BROWSER_SKILL = ROOT / "skills/browser"


@pytest.fixture(scope="module")
def local_wheel(tmp_path_factory):
    output = tmp_path_factory.mktemp("built wheels")
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(output),
         str(BROWSER_SKILL / "packages/surf-agent")],
        check=True, capture_output=True, text=True, timeout=120,
    )
    return next(output.glob("*.whl"))


def test_wheel_is_importable_without_skill_or_cli(tmp_path, local_wheel):
    script = tmp_path / "project.py"
    script.write_text(
        "import json\nfrom importlib.metadata import distribution\n"
        "import surf_agent\nfrom surf_agent import Thread\n"
        "print(json.dumps({\n"
        "    'module': surf_agent.__file__,\n"
        "    'thread': Thread.__name__,\n"
        "    'commands': [entry.name for entry in distribution('surf-agent').entry_points\n"
        "                 if entry.group == 'console_scripts'],\n"
        "}))\n"
    )
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    result = subprocess.run(
        ["uv", "run", "--no-project", "--no-config", "--isolated",
         "--with", f"surf-agent @ {local_wheel.as_uri()}",
         "--", "python", str(script)],
        cwd=tmp_path, env=env, text=True, capture_output=True, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    observed = json.loads(result.stdout)
    assert observed["thread"] == "Thread"
    assert not Path(observed["module"]).resolve().is_relative_to(ROOT)
    assert observed["commands"] == []


def copy_skill(destination: Path) -> Path:
    """An installed copy of the browser skill, runtime packages included."""
    skill = destination / "installed skill"
    shutil.copytree(BROWSER_SKILL, skill, ignore=shutil.ignore_patterns("__pycache__"))
    return skill


@pytest.fixture
def installed_skill(tmp_path):
    skill = copy_skill(tmp_path)
    working = tmp_path / "unrelated project"
    working.mkdir()
    # An unrelated project's invalid config must not affect the skill runtime.
    (working / "pyproject.toml").write_text("invalid TOML [")
    return skill / "scripts/run.py", working, os.environ.copy()


def test_installed_skill_executes_file_with_ordinary_python_semantics(installed_skill):
    launcher, working, env = installed_skill
    script_dir = working / "script files"
    script_dir.mkdir()
    (script_dir / "helper.py").write_text("VALUE = 'sibling import'\n")
    script = script_dir / "task.py"
    script.write_text(
        "import sys\nfrom pathlib import Path\nfrom helper import VALUE\n"
        "from surf_agent import Thread\n"
        "print(Thread.__name__, VALUE, Path.cwd().name, sys.argv[1:])\n"
        "print(sys.stdin.read())\n"
    )
    result = subprocess.run(
        [sys.executable, str(launcher), str(script), "two words", "--flag"],
        input="input preserved", text=True, capture_output=True,
        cwd=working, env=env, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == (
        "Thread sibling import unrelated project ['two words', '--flag']\n"
        "input preserved\n"
    )


@pytest.mark.parametrize(
    ("source", "status", "stdout", "stderr"),
    [
        ("import sys; print(sys.argv); sys.exit(7)", 7, "['-', 'two words']\n", ""),
        ("raise RuntimeError('script failure')", 1, "", "RuntimeError: script failure"),
    ],
)
def test_stdin_preserves_arguments_exits_and_errors(
    installed_skill, source, status, stdout, stderr,
):
    launcher, working, env = installed_skill
    result = subprocess.run(
        [sys.executable, str(launcher), "-", "two words"],
        input=source, text=True, capture_output=True,
        cwd=working, env=env, timeout=120,
    )
    assert result.returncode == status, result.stderr
    assert result.stdout == stdout
    assert stderr in result.stderr


def test_uv_dependency_failure_does_not_execute_script(installed_skill):
    launcher, working, env = installed_skill
    (launcher.parents[1] / "packages/surf-agent/pyproject.toml").write_text("invalid TOML [")
    result = subprocess.run(
        [sys.executable, str(launcher), "-"],
        input="print('must not run')", text=True, capture_output=True,
        cwd=working, env=env, timeout=30,
    )
    assert result.returncode != 0
    assert result.stderr
    assert result.stdout == ""


def test_missing_uv_explains_installation(installed_skill):
    launcher, working, env = installed_skill
    env["PATH"] = str(working)
    result = subprocess.run(
        [sys.executable, str(launcher), "-"], input="", text=True, capture_output=True,
        cwd=working, env=env, timeout=10,
    )
    assert result.returncode == 127
    assert "Surf requires uv" in result.stderr


@pytest.fixture
def session_launcher(installed_skill, short_tmp_path):
    """The installed launcher with a private runtime directory."""
    launcher, working, env = installed_skill
    runtime = short_tmp_path / "runtime"
    env = {**env, "XDG_RUNTIME_DIR": str(runtime)}
    interpreters: list[int] = []
    yield launcher, working, env, interpreters
    # Only signal a process that is still this test's session worker.
    for pid, args in iter_process_args():
        command = " ".join(args)
        if pid in interpreters and "surf_agent.session" in command and str(runtime) in command:
            os.kill(pid, signal.SIGKILL)


def run_session(launcher, working, env, interpreters, *arguments, source=""):
    result = subprocess.run(
        [sys.executable, str(launcher), *arguments], input=source, text=True,
        capture_output=True, cwd=working, env=env, timeout=120,
    )
    interpreters.extend(int(pid) for pid in re.findall(r"--- interpreter (\d+) ", result.stderr))
    return result


def create_session(launcher, working, env, interpreters, *arguments, source=""):
    """Create a session and return its result together with the reported id."""
    result = run_session(launcher, working, env, interpreters, "--new-session", *arguments, source=source)
    match = re.search(r"^session_id: (\S+)$", result.stdout, re.MULTILINE)
    return result, (match.group(1) if match else None)


def metadata_block(session_id: str, idle_timeout_s: int = 1800) -> str:
    return (
        "--- BEGIN session metadata ---\n"
        f"session_id: {session_id}\n"
        f"idle_timeout_s: {idle_timeout_s}\n"
        "--- END session metadata ---\n"
    )


def test_session_mode_retains_bindings_across_launcher_invocations(session_launcher):
    launcher, working, env, interpreters = session_launcher
    first, session_id = create_session(
        launcher, working, env, interpreters, "-", source="answer = 41\nprint('initialized')"
    )
    assert first.returncode == 0, first.stderr
    assert session_id is not None and re.fullmatch(r"[0-9a-f]{8}", session_id)
    # The id is the first thing the create call prints, before the cell's own output.
    assert first.stdout == metadata_block(session_id) + "initialized\n"
    assert "cell #1, created; idle timeout 1800 s" in first.stderr

    second = run_session(
        launcher, working, env, interpreters, "--session", session_id, "-", "two words",
        source=(
            "import subprocess, sys\n"
            "assert answer == 41\n"
            "# The detached worker must keep a usable interpreter and environment:\n"
            "# uv removes the temporary environment that started the first call.\n"
            "subprocess.run([sys.executable, '-c', 'import surf_agent'], check=True)\n"
            "print(answer + 1, sys.argv)\n"
        ),
    )
    assert second.returncode == 0, second.stderr
    assert second.stdout == "42 ['-', 'two words']\n"
    assert "cell #2, attached" in second.stderr
    assert "--- cell #2 ok" in second.stderr


def test_session_reset_clears_bindings(session_launcher):
    launcher, working, env, interpreters = session_launcher
    created, session_id = create_session(launcher, working, env, interpreters, "-", source="value = 7")
    assert created.returncode == 0, created.stderr
    reset = run_session(launcher, working, env, interpreters, "--session", session_id, "--reset")
    assert reset.returncode == 0, reset.stderr
    assert "bindings cleared" in reset.stderr

    after = run_session(
        launcher, working, env, interpreters, "--session", session_id, "-", source="print(value)",
    )
    assert after.returncode == 1
    assert "NameError" in after.stderr


def test_session_timeout_reports_the_ended_session(session_launcher):
    launcher, working, env, interpreters = session_launcher
    created, session_id = create_session(launcher, working, env, interpreters, "-", source="kept = 1")
    assert created.returncode == 0, created.stderr
    result = run_session(
        launcher, working, env, interpreters, "--session", session_id, "--timeout", "0.5", "-",
        source="import time\ntime.sleep(30)",
    )
    assert result.returncode == 1
    assert f"session {session_id} ended" in result.stderr
    assert "--new-session" in result.stderr
    assert "exceeded 0.5" in result.stderr
    # The session is gone rather than quietly remade.
    gone = run_session(launcher, working, env, interpreters, "--session", session_id, "-", source="pass")
    assert gone.returncode == 2
    assert "unknown session" in gone.stderr


def test_session_mode_rejects_a_file_source(session_launcher):
    launcher, working, env, interpreters = session_launcher
    script = working / "cell.py"
    script.write_text("print('must not run')\n")
    result = run_session(launcher, working, env, interpreters, "--new-session", str(script))
    assert result.returncode == 2
    assert "stdin" in result.stderr
    # The refusal names the caller's own flags and path, so the next attempt is
    # the redirect rather than re-authoring the file as a heredoc.
    assert f"`--new-session - < {script}`" in result.stderr
    assert "ordinary script" in result.stderr
    assert result.stdout == ""

    created, session_id = create_session(launcher, working, env, interpreters, "-", source="pass")
    assert created.returncode == 0, created.stderr
    reuse = run_session(launcher, working, env, interpreters, "--session", session_id, str(script))
    assert reuse.returncode == 2
    assert f"`--session {session_id} - < {script}`" in reuse.stderr

    nothing = run_session(launcher, working, env, interpreters, "--session", session_id)
    assert nothing.returncode == 2
    assert "pass '-' as the source" in nothing.stderr

    assert run_session(
        launcher, working, env, interpreters, "--kill-session", session_id
    ).returncode == 0


def test_unknown_session_ids_are_refused(session_launcher):
    launcher, working, env, interpreters = session_launcher
    result = run_session(launcher, working, env, interpreters, "--session", "deadbeef", "-", source="pass")
    assert result.returncode == 2
    assert "unknown session" in result.stderr
    assert result.stdout == ""
    # An id is not a name: text that no create call reported is refused, not created.
    assert run_session(
        launcher, working, env, interpreters, "--session", "workflow", "-", source="pass"
    ).returncode == 2


def test_kill_session_stops_the_interpreter(session_launcher):
    launcher, working, env, interpreters = session_launcher
    created, session_id = create_session(launcher, working, env, interpreters, "-", source="pass")
    assert created.returncode == 0, created.stderr

    killed = run_session(launcher, working, env, interpreters, "--kill-session", session_id)
    assert killed.returncode == 0, killed.stderr
    assert f"session {session_id} stopped" in killed.stdout

    again = run_session(launcher, working, env, interpreters, "--kill-session", session_id)
    assert again.returncode == 1
    assert f"no live session {session_id}" in again.stdout
    assert run_session(
        launcher, working, env, interpreters, "--session", session_id, "-", source="pass"
    ).returncode == 2


def test_list_sessions_reports_the_created_session(session_launcher):
    launcher, working, env, interpreters = session_launcher
    created, session_id = create_session(launcher, working, env, interpreters, "--name", "listed", "-", source="pass")
    assert created.returncode == 0, created.stderr
    assert session_id.startswith("listed-")

    listing = run_session(launcher, working, env, interpreters, "--list-sessions")
    assert listing.returncode == 0, listing.stderr
    assert session_id in listing.stdout
    assert f"cwd {working}" in listing.stdout

    assert run_session(launcher, working, env, interpreters, "--kill-session", session_id).returncode == 0
    empty = run_session(launcher, working, env, interpreters, "--list-sessions")
    assert empty.stdout == "no live sessions\n"


def test_session_idle_timeout_ends_the_interpreter(session_launcher):
    launcher, working, env, interpreters = session_launcher
    created, session_id = create_session(launcher, working, env, interpreters, "--ttl", "1", "-", source="kept = 1")
    assert created.returncode == 0, created.stderr
    assert "idle timeout 1 s" in created.stderr
    time.sleep(2)
    expired = run_session(launcher, working, env, interpreters, "--session", session_id, "-", source="print(kept)")
    assert expired.returncode == 2
    assert "unknown session" in expired.stderr


def test_options_after_the_source_belong_to_python(installed_skill):
    launcher, working, env = installed_skill
    result = subprocess.run(
        [sys.executable, str(launcher), "-", "--session", "x", "--reset"],
        input="import sys; print(sys.argv)", text=True, capture_output=True,
        cwd=working, env=env, timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout == "['-', '--session', 'x', '--reset']\n"


def load_launcher():
    """Import the launcher for its pure argument handling, without resolving dependencies."""
    spec = importlib.util.spec_from_file_location(
        "surf_launcher", ROOT / "skills/browser/scripts/run.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_launcher_option_scoping():
    launcher = load_launcher()
    ordinary = launcher.parse_arguments(["script.py", "--session", "x"])
    assert ordinary.session_mode is False
    assert ordinary.python_arguments == ["--", "script.py", "--session", "x"]
    assert launcher.parse_arguments(["-"]).session_mode is False


@pytest.mark.parametrize(
    ("arguments", "python_arguments", "with_packages"),
    [
        (["--", "script.py"], ["--", "script.py"], ()),
        (["--with", "rich", "--", "script.py"], ["--", "script.py"], ("rich",)),
        # Only the first `--` ends launcher options; the rest belongs to Python, as in `python3 --`.
        (["--", "x.py", "--", "a"], ["--", "x.py", "--", "a"], ()),
        (["--", "--", "x.py"], ["--", "--", "x.py"], ()),
        # Tokens after `--` are never launcher options.
        (["--", "--session", "x"], ["--", "--session", "x"], ()),
    ],
)
def test_launcher_double_dash_ends_launcher_options(arguments, python_arguments, with_packages):
    invocation = load_launcher().parse_arguments(arguments)
    assert invocation.session_mode is False
    assert invocation.python_arguments == python_arguments
    assert invocation.with_packages == with_packages


@pytest.mark.parametrize(
    "session_options",
    [["--session", "abc12345"], ["--new-session", "--with", "rich"]],
)
def test_launcher_double_dash_in_session_forms(session_options):
    launcher = load_launcher()
    with_separator = launcher.parse_arguments([*session_options, "--", "-"])
    assert with_separator is not None
    assert with_separator == launcher.parse_arguments([*session_options, "-"])


def runtime_request(launcher, arguments: list[str]) -> dict:
    """The request the launcher hands the runtime for these arguments."""
    invocation = launcher.parse_arguments(arguments)
    assert invocation is not None, arguments
    assert invocation.session_mode is True
    assert invocation.python_arguments[:3] == ["-m", "surf_agent.session", "run"]
    return json.loads(invocation.python_arguments[3])


def test_launcher_builds_runtime_requests():
    launcher = load_launcher()
    assert runtime_request(launcher, ["--session", "abc12345", "-"]) == {
        "op": "cell", "mode": "reuse", "session": "abc12345", "argv": ["-"]
    }
    assert runtime_request(launcher, ["--session", "abc12345", "--timeout", "5", "-", "arg"]) == {
        "op": "cell", "mode": "reuse", "session": "abc12345", "timeout": 5.0, "argv": ["-", "arg"]
    }
    assert runtime_request(launcher, ["--new-session", "-"]) == {
        "op": "cell", "mode": "new", "argv": ["-"]
    }
    assert runtime_request(launcher, ["--new-session", "--name", "demo", "--ttl", "60", "-"]) == {
        "op": "cell", "mode": "new", "name": "demo", "ttl": 60.0, "argv": ["-"]
    }
    assert runtime_request(launcher, ["--session", "abc12345", "--reset"]) == {
        "op": "reset", "session": "abc12345"
    }
    assert runtime_request(launcher, ["--kill-session", "abc12345"]) == {
        "op": "kill", "session": "abc12345"
    }
    assert runtime_request(launcher, ["--list-sessions"]) == {"op": "list"}


def test_launcher_rejects_invalid_session_arguments():
    launcher = load_launcher()
    # A file source, a bad timeout, a mistimed option, and a missing mode are refused.
    for arguments in (
        ["--new-session", "cell.py"],
        ["--session", "workflow", "cell.py"],
        ["--session", "workflow", "--timeout", "0", "-"],
        ["--session", "workflow", "--timeout", "nan", "-"],
        ["--new-session", "--ttl", "0", "-"],
        ["--session", "workflow", "--ttl", "60", "-"],
        ["--session", "workflow", "--name", "demo", "-"],
        ["--session", "workflow", "--reset", "-"],
        ["--session", "workflow", "--reset", "--timeout", "5"],
        ["--session", "workflow", "--reset", "--ttl", "5"],
        ["--new-session", "--kill-session", "abc12345"],
        ["--kill-session"],
        ["--list-sessions", "-"],
        ["--list-sessions", "--timeout", "5"],
        ["--timeout", "5", "-"],
        ["--reset"],
        ["--session"],
        ["--new-session"],
        # --with only applies where an interpreter is created.
        ["--session", "workflow", "--with", "rich", "-"],
        ["--session", "workflow", "--reset", "--with", "rich"],
        ["--kill-session", "abc12345", "--with", "rich"],
        ["--list-sessions", "--with", "rich"],
        # --with needs a value.
        ["--with"],
        ["--new-session", "-w"],
        ["--with=", "-"],
        ["--new-session", "--with=", "-"],
    ):
        assert launcher.parse_arguments(arguments) is None, arguments


def stub_uv(working: Path, env: dict) -> dict:
    """Stub only the external installer boundary; it reports the arguments it receives."""
    uv = working / "uv"
    uv.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    uv.chmod(0o755)
    return {**env, "PATH": str(working)}


def test_missing_runtime_package_fails_before_running_script(installed_skill):
    launcher, working, env = installed_skill
    (launcher.parents[1] / "packages/surf-agent/pyproject.toml").unlink()
    result = subprocess.run(
        [sys.executable, str(launcher), "-"],
        input="print('must not run')", text=True, capture_output=True,
        cwd=working, env=env, timeout=10,
    )
    assert result.returncode == 2
    assert "missing its surf-agent runtime" in result.stderr
    assert "not correctly installed" in result.stderr
    assert result.stdout == ""


def test_runtime_requirement_is_the_installed_copys_package_uri(installed_skill):
    launcher, working, env = installed_skill
    result = subprocess.run(
        [sys.executable, str(launcher), "-"], input="", text=True, capture_output=True,
        cwd=working, env=stub_uv(working, env), timeout=10,
    )
    assert result.returncode == 0, result.stderr
    package = (launcher.parents[1] / "packages/surf-agent").resolve()
    assert " " in package.as_posix()
    assert f"surf-agent @ {package.as_uri()}" in json.loads(result.stdout)


@pytest.mark.parametrize(
    ("arguments", "session_mode"),
    [
        (["-"], False),
        (["--new-session", "-"], True),
    ],
    ids=["ordinary", "session"],
)
def test_runtime_command_reuses_launcher_interpreter(installed_skill, tmp_path, arguments, session_mode):
    launcher, working, env = installed_skill
    stub_dir = tmp_path / "stub-uv"
    stub_dir.mkdir()
    uv = stub_dir / "uv"
    uv.write_text(
        f"#!{sys.executable}\n"
        "import json, os, sys\n"
        "print(json.dumps({'argv': sys.argv[1:], 'worker': os.environ.get('SURF_SESSION_WORKER_COMMAND')}))\n"
    )
    uv.chmod(0o755)
    result = subprocess.run(
        [sys.executable, str(launcher), *arguments], input="", text=True, capture_output=True,
        cwd=working, env={**env, "PATH": str(stub_dir)}, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    captured = json.loads(result.stdout)
    package = (launcher.parents[1] / "packages/surf-agent").resolve()
    expected_prefix = [
        "run", "--no-project", "--no-config", "--isolated",
        "--python", sys.executable,
        "--with", f"surf-agent @ {package.as_uri()}",
        "--", "python",
    ]
    assert captured["argv"][:len(expected_prefix)] == expected_prefix
    if session_mode:
        assert json.loads(captured["worker"]) == [
            str(uv), *expected_prefix, "-m", "surf_agent.session", "worker",
        ]
    else:
        assert captured["worker"] is None


def find_uv_python(real_uv: str, spec: str) -> str | None:
    result = subprocess.run(
        [real_uv, "python", "find", "--no-project", "--no-python-downloads", spec],
        text=True, capture_output=True, timeout=10,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def interpreter_version(python: str) -> tuple[int, int]:
    result = subprocess.run(
        [python, "-c", "import json, sys; print(json.dumps(list(sys.version_info[:2])))"],
        check=True, text=True, capture_output=True, timeout=10,
    )
    major, minor = json.loads(result.stdout)
    return (major, minor)


@pytest.mark.parametrize(
    "override_uv_python",
    [False, True],
    ids=["ignores_caller_env", "honours_uv_python"],
)
def test_uv_run_selects_interpreter_from_script_metadata(installed_skill, tmp_path, override_uv_python):
    real_uv = shutil.which("uv")
    if real_uv is None:
        pytest.skip("uv is required")
    old_python = next((p for spec in ("3.9", "3.10") if (p := find_uv_python(real_uv, spec))), None)
    if old_python is None:
        pytest.skip("requires an installed Python <3.11")
    old_major, old_minor = interpreter_version(old_python)

    launcher, working, env = installed_skill
    venv_dir = tmp_path / "old-venv"
    subprocess.run(
        [real_uv, "venv", "--no-project", "--no-python-downloads", "--python", old_python, str(venv_dir)],
        check=True, text=True, capture_output=True, timeout=30,
    )
    (working / ".python-version").write_text(f"{old_major}.{old_minor}\n")

    stub_dir = tmp_path / "stub-uv"
    stub_dir.mkdir()
    stub_uv(stub_dir, env)

    run_env = {
        **env,
        "PATH": os.pathsep.join([str(stub_dir), str(venv_dir / "bin"), env.get("PATH", "")]),
        "VIRTUAL_ENV": str(venv_dir),
        "UV_PYTHON_DOWNLOADS": "never",
    }
    run_env.pop("UV_PYTHON", None)

    expected_version = None
    if override_uv_python:
        target = next(
            ((spec, p) for spec in ("3.12", "3.13", "3.11") if (p := find_uv_python(real_uv, spec))),
            None,
        )
        if target is None:
            pytest.skip("requires an installed Python >=3.11")
        spec, target_python = target
        run_env["UV_PYTHON"] = spec
        expected_version = interpreter_version(target_python)

    result = subprocess.run(
        [real_uv, "run", str(launcher), "-"],
        input="", text=True, capture_output=True,
        cwd=working, env=run_env, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    uv_args = json.loads(result.stdout)
    interpreter = uv_args[uv_args.index("--python") + 1]
    assert Path(interpreter).is_file(), f"expected an interpreter path, got {interpreter!r}"
    assert not Path(interpreter).resolve().is_relative_to(venv_dir.resolve())
    actual_version = interpreter_version(interpreter)
    if expected_version is not None:
        assert actual_version == expected_version
    else:
        assert actual_version >= (3, 11)


@pytest.mark.parametrize(
    ("arguments", "extra_packages"),
    [
        (["--with", "rich", "-"], ["rich"]),
        (["-w", "rich", "-"], ["rich"]),
        (["--with=rich", "-"], ["rich"]),
        (["--with", "rich", "-w", "idna>=3", "--with=six", "-"], ["rich", "idna>=3", "six"]),
        # uv owns the package syntax, so a comma list stays one value.
        (["--with", "rich,idna", "-"], ["rich,idna"]),
        (["--new-session", "--with", "rich", "--name", "demo", "-"], ["rich"]),
        (["--with", "rich", "--new-session", "-w", "idna", "--name", "demo", "-"], ["rich", "idna"]),
        # After the source, the option belongs to the script.
        (["-", "--with", "rich"], []),
    ],
)
def test_with_packages_reach_uv_unchanged_after_the_runtime_requirement(installed_skill, arguments, extra_packages):
    launcher, working, env = installed_skill
    result = subprocess.run(
        [sys.executable, str(launcher), *arguments], input="", text=True, capture_output=True,
        cwd=working, env=stub_uv(working, env), timeout=10,
    )
    assert result.returncode == 0, result.stderr
    uv_arguments = json.loads(result.stdout)
    separator = uv_arguments.index("--")
    uv_options = uv_arguments[:separator]
    requested = [uv_options[i + 1] for i, value in enumerate(uv_options) if value == "--with"]
    # The first requirement is the surf-agent runtime; the rest follow in the order given.
    assert requested[0].startswith("surf-agent @ ")
    assert requested[1:] == extra_packages
    assert uv_arguments[separator + 1] == "python"


def build_local_package_wheel(directory: Path) -> Path:
    """A pure-Python wheel with one module, written directly so no build backend or network is needed."""
    wheel = directory / "extra_probe-1.0-py3-none-any.whl"
    dist_info = "extra_probe-1.0.dist-info"
    files = {
        "extra_probe.py": "VALUE = 'extra package'\n",
        f"{dist_info}/METADATA": "Metadata-Version: 2.1\nName: extra-probe\nVersion: 1.0\n",
        f"{dist_info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
    }
    files[f"{dist_info}/RECORD"] = "".join(f"{name},,\n" for name in files) + f"{dist_info}/RECORD,,\n"
    with zipfile.ZipFile(wheel, "w") as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return wheel


def test_session_created_with_extra_package_keeps_it_importable(session_launcher, tmp_path):
    launcher, working, env, interpreters = session_launcher
    extra = build_local_package_wheel(tmp_path)
    probe = "import extra_probe\nprint(extra_probe.VALUE)\n"

    # An ordinary run gets the package too.
    ordinary = run_session(launcher, working, env, interpreters, "--with", str(extra), "-", source=probe)
    assert ordinary.returncode == 0, ordinary.stderr
    assert ordinary.stdout == "extra package\n"

    created, session_id = create_session(
        launcher, working, env, interpreters, "--with", str(extra), "-", source=probe
    )
    assert created.returncode == 0, created.stderr
    assert session_id is not None
    assert created.stdout == metadata_block(session_id) + "extra package\n"

    later = run_session(launcher, working, env, interpreters, "--session", session_id, "-", source=probe)
    assert later.returncode == 0, later.stderr
    assert later.stdout == "extra package\n"

    killed = run_session(launcher, working, env, interpreters, "--kill-session", session_id)
    assert killed.returncode == 0, killed.stderr


def test_source_edit_reaches_the_next_launch(installed_skill):
    launcher, working, env = installed_skill
    module = launcher.parents[1] / "packages/surf-agent/src/surf_agent/__init__.py"
    original = module.read_text()
    probe = "import surf_agent\nprint(surf_agent.SOURCE_MARKER)\n"

    def launch():
        result = subprocess.run(
            [sys.executable, str(launcher), "-"], input=probe, text=True,
            capture_output=True, cwd=working, env=env, timeout=120,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    module.write_text(original + "\nSOURCE_MARKER = 'before'\n")
    assert launch() == "before"
    # A different size keeps Python's bytecode check from hiding a stale install;
    # pyproject.toml stays untouched, so only the package's cache-keys can notice.
    module.write_text(original + "\nSOURCE_MARKER = 'after the edit'\n")
    assert launch() == "after the edit"
