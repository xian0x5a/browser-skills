"""Distribute every skill with its references and the runtime the browser skill ships."""

import json
from pathlib import Path
import re
import shutil
import subprocess
import tomllib

import pytest


@pytest.mark.skipif(shutil.which("npm") is None, reason="npm is needed to inspect the skill package")
def test_skill_distribution_contains_executable_payload():
    root = Path(__file__).resolve().parents[1]
    # Exercise the cache exclusions with files npm would otherwise ship.
    source = root / "skills/browser/packages/surf-agent/src"
    stray = [source / "__pycache__/x.pyc", source / ".pytest_cache/state"]
    created = [path for path in stray if not path.parent.exists()]
    for path in stray:
        path.parent.mkdir(exist_ok=True)
        path.write_text("cache")
    try:
        result = subprocess.run(
            ["npm", "pack", "--dry-run", "--json", "--ignore-scripts"],
            cwd=root, capture_output=True, text=True, check=True, timeout=20,
        )
    finally:
        for path in stray:
            path.unlink()
        for path in created:
            path.parent.rmdir()
    packed = json.loads(result.stdout)
    # npm 12 keys the report by package name; earlier versions return a list.
    (package,) = packed.values() if isinstance(packed, dict) else packed
    paths = {item["path"] for item in package["files"]}
    documents = {
        path.relative_to(root).as_posix()
        for pattern in ("skills/*/SKILL.md", "skills/*/docs/**/*.md")
        for path in root.glob(pattern)
    }
    runtime = {
        path.relative_to(root).as_posix()
        for distribution in ("surf-agent", "surf-google-search")
        for path in [root / "skills/browser/packages" / distribution / "pyproject.toml",
                     *(root / "skills/browser/packages" / distribution / "src").rglob("*.py")]
        if "__pycache__" not in path.parts
    }
    assert len(runtime) > 2
    assert documents | runtime | {
        "skills/browser/scripts/run.py",
        "skills/google-search/scripts/run.py",
    } <= paths
    assert not any(path.endswith("runtime-revision") for path in paths)
    assert not any(path.startswith("tests/") or "/tests/" in path for path in paths)
    assert not any(
        "__pycache__" in path or path.endswith(".pyc") or ".pytest_cache" in path
        for path in paths
    )


def test_every_skill_frontmatter_parses_as_yaml():
    # Installers skip a skill whose frontmatter is invalid YAML, and an unquoted
    # value containing ": " is one: `npx skills update` then fails with no reason.
    import yaml

    root = Path(__file__).resolve().parents[1]
    for skill in sorted(root.glob("skills/*/SKILL.md")):
        frontmatter = skill.read_text().split("---\n")[1]
        fields = yaml.safe_load(frontmatter)
        assert fields["name"] == skill.parent.name, skill
        assert isinstance(fields["description"], str) and fields["description"], skill


def _pep723_script_metadata(path: Path) -> dict:
    # PEP 723 inline script metadata regex.
    pattern = re.compile(
        r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$"
    )
    blocks = [m for m in pattern.finditer(path.read_text()) if m.group("type") == "script"]
    assert len(blocks) == 1, f"expected one PEP 723 script block in {path}"
    body = "".join(
        line[2:] if line.startswith("# ") else line[1:]
        for line in blocks[0].group("content").splitlines(keepends=True)
    )
    return tomllib.loads(body)


@pytest.mark.parametrize(
    ("launcher_path", "packages"),
    [
        ("skills/browser/scripts/run.py", ["surf-agent"]),
        ("skills/google-search/scripts/run.py", ["surf-agent", "surf-google-search"]),
    ],
    ids=["browser", "google-search"],
)
def test_launcher_requires_python_matches_runtime_packages(launcher_path, packages):
    root = Path(__file__).resolve().parents[1]
    launcher_requires = _pep723_script_metadata(root / launcher_path).get("requires-python")
    assert launcher_requires, f"{launcher_path} is missing requires-python"
    for distribution in packages:
        pyproject = root / "skills/browser/packages" / distribution / "pyproject.toml"
        package_requires = tomllib.loads(pyproject.read_text())["project"]["requires-python"]
        assert launcher_requires == package_requires, (
            f"{launcher_path} ({launcher_requires!r}) != {distribution} ({package_requires!r})"
        )
