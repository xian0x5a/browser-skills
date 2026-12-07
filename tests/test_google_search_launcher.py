"""Process-level contracts for the Google Search skill launcher."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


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
