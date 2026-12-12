"""How the server starts child processes.

Every one gets CREATE_NO_WINDOW, so no console window flashes on Windows, and a
stdin of its own, since the server's carries the MCP messages. This scans the
source, so a new subprocess call without them fails here instead of on
someone's desktop.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "kicad_mcp"
LAUNCHERS = {"run", "Popen", "call", "check_call", "check_output"}


def _launches_without(keyword):
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
                    and node.func.attr in LAUNCHERS
                    and not any(k.arg == keyword for k in node.keywords)):
                yield f"{path.relative_to(SRC)}:{node.lineno}"


def test_every_subprocess_hides_its_window():
    assert list(_launches_without("creationflags")) == []


def test_no_subprocess_inherits_stdin():
    assert list(_launches_without("stdin")) == []


def test_no_shell_launchers():
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "os.system(" not in text and "os.startfile(" not in text, path.name
