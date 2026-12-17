"""Process-level contracts for the Google Search skill launcher."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


def install_skills(destination: Path, *names: str) -> Path:
    for name in names:
        shutil.copytree(ROOT / "skills" / name, destination / name,
                        ignore=shutil.ignore_patterns(".*", "__pycache__"))
    return destination / "google-search/scripts/run.py"


def test_requires_the_sibling_browser_skill(tmp_path):
    launcher = install_skills(tmp_path / "skills", "google-search")
    result = subprocess.run(
        [sys.executable, str(launcher), "query"],
        text=True, capture_output=True, cwd=tmp_path,
        timeout=10,
    )
    assert result.returncode == 2
    assert "browser skill" in result.stderr
    assert result.stdout == ""


def test_both_requirements_come_from_the_browser_skill(tmp_path):
    skills = tmp_path / "skill files"
    launcher = install_skills(skills, "browser", "google-search")
    # Stub only the external installer boundary; it reports the arguments it receives.
    uv = tmp_path / "uv"
    uv.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    uv.chmod(0o755)
    result = subprocess.run(
        [sys.executable, str(launcher), "query"],
        text=True, capture_output=True, cwd=tmp_path,
        env={**os.environ, "PATH": str(tmp_path)}, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    arguments = json.loads(result.stdout)
    requested = [arguments[i + 1] for i, value in enumerate(arguments) if value == "--with"]
    packages = (skills / "browser/packages").resolve()
    assert requested == [
        f"surf-agent @ {(packages / 'surf-agent').as_uri()}",
        f"surf-google-search @ {(packages / 'surf-google-search').as_uri()}",
    ]


def test_missing_runtime_package_fails_before_running(tmp_path):
    skills = tmp_path / "skills"
    launcher = install_skills(skills, "browser", "google-search")
    (skills / "browser/packages/surf-google-search/pyproject.toml").unlink()
    result = subprocess.run(
        [sys.executable, str(launcher), "query"],
        text=True, capture_output=True, cwd=tmp_path, timeout=10,
    )
    assert result.returncode == 2
    assert "not correctly installed" in result.stderr
    assert result.stdout == ""


def test_routes_arguments_to_the_installed_cli(tmp_path):
    launcher = install_skills(tmp_path / "skills", "browser", "google-search")
    working = tmp_path / "unrelated project"
    working.mkdir()
    # Neither the caller's project config nor a same-named module in its working
    # directory may replace the shipped runtime.
    (working / "pyproject.toml").write_text("invalid TOML [")
    (working / "surf_google_search").mkdir()
    (working / "surf_google_search/__main__.py").write_text("print('shadowed')\n")
    result = subprocess.run(
        [sys.executable, str(launcher), "--page-count", "9", "query"],
        text=True, capture_output=True, cwd=working, timeout=120,
    )
    assert result.returncode != 0, result.stdout
    output = json.loads(result.stdout)
    assert output["ok"] is False
    assert output["error"]["type"] == "invalid_request"


def test_runtime_command_reuses_launcher_interpreter(tmp_path):
    skills = tmp_path / "skill files"
    launcher = install_skills(skills, "browser", "google-search")
    stub_dir = tmp_path / "stub-uv"
    stub_dir.mkdir()
    uv = stub_dir / "uv"
    uv.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    uv.chmod(0o755)
    result = subprocess.run(
        [sys.executable, str(launcher), "query"],
        text=True, capture_output=True, cwd=tmp_path,
        env={**os.environ, "PATH": str(stub_dir)}, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    packages = (skills / "browser/packages").resolve()
    assert json.loads(result.stdout) == [
        "run", "--no-project", "--no-config", "--isolated",
        "--python", sys.executable,
        "--with", f"surf-agent @ {(packages / 'surf-agent').as_uri()}",
        "--with", f"surf-google-search @ {(packages / 'surf-google-search').as_uri()}",
        "--", "python", "-P", "-m", "surf_google_search", "query",
    ]


def _find_uv_python(real_uv: str, spec: str) -> str | None:
    result = subprocess.run(
        [real_uv, "python", "find", "--no-project", "--no-python-downloads", spec],
        text=True, capture_output=True, timeout=10,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def _interpreter_version(python: str) -> tuple[int, int]:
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
def test_uv_run_selects_interpreter_from_script_metadata(tmp_path, override_uv_python):
    real_uv = shutil.which("uv")
    if real_uv is None:
        pytest.skip("uv is required")
    old_python = next((p for spec in ("3.9", "3.10") if (p := _find_uv_python(real_uv, spec))), None)
    if old_python is None:
        pytest.skip("requires an installed Python <3.11")
    old_major, old_minor = _interpreter_version(old_python)

    launcher = install_skills(tmp_path / "skills", "browser", "google-search")
    working = tmp_path / "unrelated project"
    working.mkdir()
    (working / "pyproject.toml").write_text("invalid TOML [")
    (working / ".python-version").write_text(f"{old_major}.{old_minor}\n")

    venv_dir = tmp_path / "old-venv"
    subprocess.run(
        [real_uv, "venv", "--no-project", "--no-python-downloads", "--python", old_python, str(venv_dir)],
        check=True, text=True, capture_output=True, timeout=30,
    )

    stub_dir = tmp_path / "stub-uv"
    stub_dir.mkdir()
    uv = stub_dir / "uv"
    uv.write_text(f"#!{sys.executable}\nimport json, sys\nprint(json.dumps(sys.argv[1:]))\n")
    uv.chmod(0o755)

    run_env = {
        **os.environ,
        "PATH": os.pathsep.join([str(stub_dir), str(venv_dir / "bin"), os.environ.get("PATH", "")]),
        "VIRTUAL_ENV": str(venv_dir),
        "UV_PYTHON_DOWNLOADS": "never",
    }
    run_env.pop("UV_PYTHON", None)

    expected_version = None
    if override_uv_python:
        target = next(
            ((spec, p) for spec in ("3.12", "3.13", "3.11") if (p := _find_uv_python(real_uv, spec))),
            None,
        )
        if target is None:
            pytest.skip("requires an installed Python >=3.11")
        spec, target_python = target
        run_env["UV_PYTHON"] = spec
        expected_version = _interpreter_version(target_python)

    result = subprocess.run(
        [real_uv, "run", str(launcher), "query"],
        text=True, capture_output=True, cwd=working, env=run_env, timeout=30,
    )
    assert result.returncode == 0, result.stderr
    uv_args = json.loads(result.stdout)
    interpreter = uv_args[uv_args.index("--python") + 1]
    assert Path(interpreter).is_file(), f"expected an interpreter path, got {interpreter!r}"
    assert not Path(interpreter).resolve().is_relative_to(venv_dir.resolve())
    actual_version = _interpreter_version(interpreter)
    if expected_version is not None:
        assert actual_version == expected_version
    else:
        assert actual_version >= (3, 11)
