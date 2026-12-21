"""server.json (MCP Registry) must describe the package pyproject.toml builds."""

from __future__ import annotations

import json
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _project() -> dict[str, str]:
    text = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    block = text.split("[project]", 1)[1].split("\n[", 1)[0]
    return dict(re.findall(r'^(name|version) = "([^"]+)"', block, re.M))


def test_server_json_matches_pyproject():
    project = _project()
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    (package,) = server["packages"]
    assert package["registryType"] == "pypi"
    assert package["identifier"] == project["name"]
    assert package["version"] == server["version"] == project["version"]
    assert len(server["description"]) <= 100


def test_readme_names_the_registry_server():
    """PyPI ownership check: the registry looks for this line in the long description."""
    server = json.loads((ROOT / "server.json").read_text(encoding="utf-8"))
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    assert f"mcp-name: {server['name']}" in readme


def test_server_reports_the_package_version():
    source = (ROOT / "src" / "kicad_mcp" / "server.py").read_text(encoding="utf-8")
    assert f'version="{_project()["version"]}"' in source
