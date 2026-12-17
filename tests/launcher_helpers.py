"""Shared helpers for launcher process-level tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


def write_stub_uv(directory: Path, *, report_worker: bool = False) -> Path:
    """Write a fake uv executable that prints its arguments as JSON."""
    uv = directory / "uv"
    if report_worker:
        body = (
            "import json, os, sys\n"
            "print(json.dumps({'argv': sys.argv[1:], "
            "'worker': os.environ.get('SURF_SESSION_WORKER_COMMAND')}))\n"
        )
    else:
        body = "import json, sys\nprint(json.dumps(sys.argv[1:]))\n"
    uv.write_text(f"#!{sys.executable}\n{body}")
    uv.chmod(0o755)
    return uv


def python_option(uv_args: list[str]) -> str:
    """Return the interpreter argument passed to uv's --python option."""
    return uv_args[uv_args.index("--python") + 1]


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


def _isolated_uv_env(env: dict[str, str], cache_dir: Path) -> dict[str, str]:
    isolated = {
        **env,
        "UV_CACHE_DIR": str(cache_dir),
        "UV_PYTHON_DOWNLOADS": "never",
    }
    isolated.pop("UV_PYTHON", None)
    isolated.pop("UV_NO_CACHE", None)
    return isolated


def assert_uv_run_ignores_caller_env(
    launcher: Path,
    launcher_args: list[str],
    working: Path,
    tmp_path: Path,
    env: dict[str, str],
) -> None:
    """Verify `uv run <launcher>` passes over an older active venv and .python-version."""
    real_uv = shutil.which("uv")
    if real_uv is None:
        pytest.skip("uv is required")
    old_python = next(
        (p for spec in ("3.9", "3.10") if (p := find_uv_python(real_uv, spec))),
        None,
    )
    if old_python is None:
        pytest.skip("requires an installed Python <3.11")
    old_major, old_minor = interpreter_version(old_python)

    cache_dir = tmp_path / "uv-cache"
    venv_env = _isolated_uv_env(env, cache_dir)
    venv_dir = tmp_path / "old-venv"
    subprocess.run(
        [real_uv, "venv", "--no-project", "--no-python-downloads", "--python", old_python, str(venv_dir)],
        check=True, text=True, capture_output=True, env=venv_env, timeout=30,
    )
    (working / ".python-version").write_text(f"{old_major}.{old_minor}\n")

    stub_dir = tmp_path / "stub-uv"
    stub_dir.mkdir()
    write_stub_uv(stub_dir)

    run_env = {
        **venv_env,
        "PATH": os.pathsep.join([str(stub_dir), str(venv_dir / "bin"), env.get("PATH", "")]),
        "VIRTUAL_ENV": str(venv_dir),
    }

    result = subprocess.run(
        [real_uv, "run", str(launcher), *launcher_args],
        input="", text=True, capture_output=True, cwd=working, env=run_env, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    interpreter = python_option(json.loads(result.stdout))
    assert Path(interpreter).is_file(), f"expected an interpreter path, got {interpreter!r}"
    assert not Path(interpreter).resolve().is_relative_to(venv_dir.resolve())
    assert interpreter_version(interpreter) >= (3, 11)


def assert_uv_run_honours_uv_python(
    launcher: Path,
    launcher_args: list[str],
    working: Path,
    tmp_path: Path,
    env: dict[str, str],
) -> None:
    """Verify `uv run <launcher>` honours UV_PYTHON when it differs from uv's default pick."""
    real_uv = shutil.which("uv")
    if real_uv is None:
        pytest.skip("uv is required")

    stub_dir = tmp_path / "stub-uv"
    stub_dir.mkdir()
    write_stub_uv(stub_dir)

    cache_dir = tmp_path / "uv-cache"
    base_env = _isolated_uv_env(env, cache_dir)
    base_env.pop("VIRTUAL_ENV", None)
    base_env["PATH"] = os.pathsep.join([str(stub_dir), env.get("PATH", "")])

    baseline = subprocess.run(
        [real_uv, "run", str(launcher), *launcher_args],
        input="", text=True, capture_output=True, cwd=working, env=base_env, timeout=30,
    )
    assert baseline.returncode == 0, baseline.stderr
    default_interpreter = python_option(json.loads(baseline.stdout))
    assert Path(default_interpreter).is_file(), f"expected an interpreter path, got {default_interpreter!r}"
    default_version = interpreter_version(default_interpreter)

    target = next(
        (
            (spec, version)
            for spec in ("3.14", "3.13", "3.12", "3.11")
            if (p := find_uv_python(real_uv, spec))
            and (version := interpreter_version(p)) != default_version
        ),
        None,
    )
    if target is None:
        pytest.skip("requires an installed Python >=3.11 distinct from uv's default")
    target_spec, target_version = target

    override = subprocess.run(
        [real_uv, "run", str(launcher), *launcher_args],
        input="", text=True, capture_output=True, cwd=working,
        env={**base_env, "UV_PYTHON": target_spec}, timeout=30,
    )
    assert override.returncode == 0, override.stderr
    interpreter = python_option(json.loads(override.stdout))
    assert Path(interpreter).is_file(), f"expected an interpreter path, got {interpreter!r}"
    assert interpreter_version(interpreter) == target_version
