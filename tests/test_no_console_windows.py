"""No tool may flash a console window on Windows while the server works.

Every child process is started with CREATE_NO_WINDOW; this scans the source
so a new subprocess call without it fails here instead of on someone's desktop.
"""

from __future__ import annotations

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src" / "kicad_mcp"
LAUNCHERS = {"run", "Popen", "call", "check_call", "check_output"}


def _launches_without_flag():
    for path in sorted(SRC.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and isinstance(node.func.value, ast.Name) and node.func.value.id == "subprocess"
                    and node.func.attr in LAUNCHERS
                    and not any(k.arg == "creationflags" for k in node.keywords)):
                yield f"{path.relative_to(SRC)}:{node.lineno}"


def test_every_subprocess_hides_its_window():
    assert list(_launches_without_flag()) == []


def test_no_shell_launchers():
    for path in sorted(SRC.rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert "os.system(" not in text and "os.startfile(" not in text, path.name
