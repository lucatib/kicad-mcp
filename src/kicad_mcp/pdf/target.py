"""Where an import's pages go: a new project, or new sheets of an existing one.

`mode` is "new", "add" or "auto". "auto" adds a single page to the project open
in KiCad and makes a new project otherwise. KiCad 10 has no schematic IPC, so
the open project is found from the PCB editor's board when it is open, else
from KiCad's own list of open projects, kept only when KiCad is running and a
window of it names that project: the list outlives KiCad, so it alone could
name a project closed long ago.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .. import access, hierarchy
from ..errors import ToolInputError

MODES = ("new", "add", "auto")
IMAGES = ("kicad.exe", "eeschema.exe", "pcbnew.exe")


@dataclass
class Target:
    mode: str               # "new" or "add"
    root: Path | None       # the root schematic to add to
    reason: str


def project_root(path: str | Path) -> Path:
    """The root schematic of the project `path` names: its .kicad_pro, any schematic in it, or its folder."""
    p = Path(path).expanduser()
    if p.suffix == ".kicad_pro":
        pros = [p] if p.is_file() else []
    else:
        folder = p if p.is_dir() else hierarchy.find_project_dir(p) if p.suffix == ".kicad_sch" and p.exists() else None
        pros = sorted(folder.glob("*.kicad_pro")) if folder else []
    if len(pros) != 1:
        raise ToolInputError(f"No KiCad project at {p}." if not pros else
                             f"Several projects in {p}: " + ", ".join(q.name for q in pros) + ".",
                             remedy="Pass the project's .kicad_pro.")
    root = pros[0].with_suffix(".kicad_sch")
    if not root.is_file():
        raise ToolInputError(f"{pros[0].name} has no root schematic {root.name}.",
                             remedy="Open the project in KiCad and save its schematic once.")
    return root.resolve()


def check(mode: str, project: str | None) -> None:
    """Refuse a bad mode or project before any page is read."""
    resolve_early = mode not in MODES or (mode == "new" and project)
    if resolve_early:
        resolve(None, mode, project, 1, True)
    if project:
        project_root(project)


def resolve(install, mode: str, project: str | None, pages: int, explicit_out: bool) -> Target:
    if mode not in MODES:
        raise ToolInputError(f"mode {mode!r}.", remedy="Use 'new', 'add' or 'auto'.")
    if mode == "new":
        if project:
            raise ToolInputError("project= names a project to add to; mode 'new' makes one.",
                                 remedy="Pass mode='add', or leave project out.")
        return Target("new", None, "asked")
    if project:
        return Target("add", project_root(project), "asked")
    if mode == "add":
        root, why = open_project(install)
        if root is None:
            raise ToolInputError(f"No project to add to: {why}.",
                                 remedy="Pass project= (its .kicad_pro or folder), or mode='new'.")
        return Target("add", root, why)
    if explicit_out:
        return Target("new", None, "output_dir or project_name given")
    if pages != 1:
        return Target("new", None, "several pages")
    root, why = open_project(install)
    return Target("add", root, f"one page and {why}") if root else Target("new", None, why)


def open_project(install) -> tuple[Path | None, str]:
    """The root schematic of the project open in KiCad, and how it was found (or why none was)."""
    board = _live_board()
    if board is not None:
        try:
            root = project_root(Path(board).with_suffix(".kicad_pro"))
            return _allowed(root, f"{root.stem} open in KiCad's PCB editor")
        except ToolInputError:
            pass
    titles = _running_titles()
    if titles is None:
        return None, "cannot tell which project KiCad has open (open its PCB editor, or pass project=)"
    if not titles:
        return None, "KiCad is not running"
    listed: list[Path] = []
    for cfg in _config_files()[:1]:
        try:
            system = json.loads(cfg.read_text(encoding="utf-8")).get("system", {})
        except (OSError, ValueError):
            continue
        for p in [*system.get("open_projects", []), *system.get("file_history", [])[:10]]:
            q = Path(p)
            if q.suffix == ".kicad_pro" and q.is_file() and q.resolve() not in listed:
                listed.append(q.resolve())
    shown = [p for p in listed if any(_names(t, p.stem) for t in titles)]
    if not shown:
        return None, "no project open in KiCad"
    if len(shown) > 1:
        return None, "several projects open in KiCad: " + ", ".join(p.stem for p in shown)
    try:
        root = project_root(shown[0])
    except ToolInputError as exc:
        return None, str(exc)
    return _allowed(root, f"{root.stem} open in KiCad")


def _allowed(root: Path, why: str) -> tuple[Path | None, str]:
    if not access.inside_roots(root):
        return None, f"{root.stem} is open in KiCad but outside the folders this server may use"
    return root, why


def _names(title: str, stem: str) -> bool:
    """A window title names the project: its name as a whole word (a path or 'name — KiCad')."""
    return re.search(r"(?<![\w-])" + re.escape(stem) + r"(?![\w-])", title) is not None


# --- what the machine shows (replaced in tests) ---------------------------------------


def _live_board() -> Path | None:
    try:
        from kipy import KiCad

        from ..pcb_live import saved_path

        return saved_path(KiCad(client_name="kicad-mcp-import", timeout_ms=500).get_board())
    except Exception:  # noqa: BLE001 - no KiCad, no PCB editor, no API: no live board
        return None


def _running_titles() -> list[str] | None:
    """Window titles of KiCad's processes ([] when none runs); None where they cannot be listed."""
    if sys.platform != "win32":
        return None
    titles = []
    for image in IMAGES:
        try:
            out = subprocess.run(["tasklist", "/v", "/fo", "csv", "/nh", "/fi", f"imagename eq {image}"],
                                 capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        except (OSError, subprocess.SubprocessError):
            return None
        for row in csv.reader(io.StringIO(out)):
            if len(row) >= 9 and row[0].lower() == image:
                titles.append(row[8])
    return titles


def _config_files() -> list[Path]:
    """KiCad's kicad.json files, newest first."""
    if sys.platform == "win32":
        base = Path(os.environ.get("APPDATA", "")) / "kicad"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Preferences" / "kicad"
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "kicad"
    files = list(base.glob("*/kicad.json")) if base.is_dir() else []
    return sorted(files, key=lambda f: f.stat().st_mtime, reverse=True)
