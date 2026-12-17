"""Process-level contracts for the Google Search skill launcher."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from tests.launcher_helpers import (
    assert_uv_run_honours_uv_python,
    assert_uv_run_ignores_caller_env,
    python_option,
    write_stub_uv,
)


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
    write_stub_uv(tmp_path)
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
    launcher = install_skills(tmp_path / "skill files", "browser", "google-search")
    stub_dir = tmp_path / "stub-uv"
    stub_dir.mkdir()
    write_stub_uv(stub_dir)
    result = subprocess.run(
        [sys.executable, str(launcher), "query"],
        text=True, capture_output=True, cwd=tmp_path,
        env={**os.environ, "PATH": str(stub_dir)}, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert python_option(json.loads(result.stdout)) == sys.executable


def test_leaves_installed_browser_skill_unmodified(tmp_path):
    skills = tmp_path / "skills"
    launcher = install_skills(skills, "browser", "google-search")
    browser_skill = skills / "browser"
    before = sorted(p.relative_to(browser_skill) for p in browser_skill.rglob("*"))

    stub_dir = tmp_path / "stub-uv"
    stub_dir.mkdir()
    write_stub_uv(stub_dir)

    env = {**os.environ, "PATH": str(stub_dir)}
    env.pop("PYTHONDONTWRITEBYTECODE", None)
    env.pop("PYTHONPYCACHEPREFIX", None)

    result = subprocess.run(
        [sys.executable, str(launcher), "query"],
        text=True, capture_output=True, cwd=tmp_path,
        env=env, timeout=10,
    )
    assert result.returncode == 0, result.stderr
    after = sorted(p.relative_to(browser_skill) for p in browser_skill.rglob("*"))
    assert after == before


def test_uv_run_ignores_older_caller_environment(tmp_path):
    launcher = install_skills(tmp_path / "skills", "browser", "google-search")
    working = tmp_path / "unrelated project"
    working.mkdir()
    (working / "pyproject.toml").write_text("invalid TOML [")
    assert_uv_run_ignores_caller_env(launcher, ["query"], working, tmp_path, os.environ.copy())


def test_uv_run_honours_uv_python(tmp_path):
    launcher = install_skills(tmp_path / "skills", "browser", "google-search")
    working = tmp_path / "unrelated project"
    working.mkdir()
    (working / "pyproject.toml").write_text("invalid TOML [")
    assert_uv_run_honours_uv_python(launcher, ["query"], working, tmp_path, os.environ.copy())
