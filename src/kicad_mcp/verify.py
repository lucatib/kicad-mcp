"""kicad-cli checks of a schematic edit: whole project, in parallel, remembered.

An edit to one sheet is proved on the whole project it belongs to (root
sheet and every sub-sheet, with its .kicad_pro and sym-lib-table), so a
connection that leaves the sheet through a sheet pin is part of the check.

The four kicad-cli runs (netlist and ERC, before and after) do not depend on
each other and run at once. Each result is kept, keyed by the exact content
of every file it was computed from, as a future: a check started early (the
"before" side, while the edit is still being worked out) is picked up when
it is needed, and a dry run followed by the same real edit costs nothing the
second time.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import threading
from collections import OrderedDict
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

from . import cli as kcli
from .errors import ToolInputError

_SHEETFILE = re.compile(r'\(property\s+"Sheetfile"\s+"((?:[^"\\]|\\.)*)"')
_EXTRA = ("sym-lib-table", "fp-lib-table")
_LIBS = "kicad-mcp-libraries.txt"  # beside the copy: when the project's own libraries last changed
_POOL = ThreadPoolExecutor(max_workers=4, thread_name_prefix="kicad-check")
_CACHE: OrderedDict[tuple, Future] = OrderedDict()
_LOCK = threading.Lock()
_CACHE_SIZE = 64


class Project:
    """The files an edit of `path` is checked with, and their current text."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path).resolve()
        self.root = _root_of(self.path)
        self.sheets = _sheets_from(self.root)
        if self.path not in self.sheets:  # a sheet the root does not reach: check it on its own
            self.root, self.sheets = self.path, [self.path]
        folder = self.root.parent
        self.extras = [p for p in [self.root.with_suffix(".kicad_pro"), *(folder / n for n in _EXTRA)] if p.is_file()]
        self.base = Path(os.path.commonpath([str(p.parent) for p in self.sheets + self.extras]))
        self._texts = {p: p.read_text(encoding="utf-8") for p in self.sheets + self.extras if p != self.path}
        # The copy is checked against the project's own libraries where they are: without
        # them KiCad warns of every symbol from one.
        for p in self.extras:
            if p.name in _EXTRA:
                self._texts[p] = self._texts[p].replace("${KIPRJMOD}", folder.as_posix())
        stamps = [(p.name, p.stat().st_mtime_ns) for p in sorted(folder.glob("*.kicad_sym"))]
        self._stamp = "\n".join(f"{name} {when}" for name, when in stamps)

    def files(self, edited_text: str) -> tuple[tuple[str, str], ...]:
        """(path relative to base, text) of every file, with the edited sheet's text in place."""
        texts = {**self._texts, self.path: edited_text}
        files = [(p.relative_to(self.base).as_posix(), t) for p, t in texts.items()]
        return tuple(sorted(files + ([(_LIBS, self._stamp)] if self._stamp else [])))

    @property
    def root_rel(self) -> str:
        return self.root.relative_to(self.base).as_posix()


def _root_of(path: Path) -> Path:
    """The project's root sheet: <name>.kicad_sch beside the <name>.kicad_pro, else the sheet itself."""
    pros = sorted(path.parent.glob("*.kicad_pro"))
    for pro in pros:
        root = pro.with_suffix(".kicad_sch")
        if root.is_file():
            return root.resolve()
    return path


def _sheets_from(root: Path) -> list[Path]:
    seen: list[Path] = []
    todo = [root]
    while todo:
        sheet = todo.pop()
        if sheet in seen or not sheet.is_file():
            continue
        seen.append(sheet)
        text = sheet.read_text(encoding="utf-8")
        todo += [(sheet.parent / m.replace('\\"', '"')).resolve() for m in _SHEETFILE.findall(text)]
    return seen


def _key(files) -> str:
    h = hashlib.sha256()
    for rel, text in files:
        h.update(rel.encode())
        h.update(b"\0")
        h.update(text.encode("utf-8"))
        h.update(b"\0")
    return h.hexdigest()


def _materialise(tmp: str, files) -> None:
    for rel, text in files:
        out = Path(tmp) / rel
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")


def _netlist_job(install, files, root_rel: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-check-") as tmp:
        _materialise(tmp, files)
        root = Path(tmp) / root_rel
        result = kcli.export_netlist(install, root, output=root.with_suffix(".net.xml"))
        if not result.get("output_file"):
            raise ToolInputError(
                f"kicad-cli could not export a netlist for {root.name}: {result.get('stderr') or result.get('stdout')}",
                remedy="Run schematic_netlist on the file to see what KiCad reports.")
        return kcli.parse_kicadxml_netlist(result["output_file"])


def _erc_job(install, files, root_rel: str) -> int:
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-check-") as tmp:
        _materialise(tmp, files)
        return kcli.erc_violation_count(install, Path(tmp) / root_rel)


def _submit(kind: str, job, install, files, root_rel: str) -> Future:
    key = (kind, root_rel, _key(files))
    with _LOCK:
        future = _CACHE.get(key)
        if future is not None and not (future.done() and future.exception() is not None):
            _CACHE.move_to_end(key)
            return future
        future = _POOL.submit(job, install, files, root_rel)
        _CACHE[key] = future
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.popitem(last=False)
        return future


def start(install, project: Project, text: str) -> tuple[Future, Future]:
    """Begin (or find) the netlist and ERC of the project with `text` as the edited sheet."""
    files = project.files(text)
    return (_submit("netlist", _netlist_job, install, files, project.root_rel),
            _submit("erc", _erc_job, install, files, project.root_rel))


def sheet_netlist(install, text: str, name: str = "sheet.kicad_sch") -> dict:
    """The netlist of one sheet on its own (its local view, for geometry), remembered."""
    files = ((name, text),)
    return _submit("netlist", _netlist_job, install, files, name).result()


def clear() -> None:
    with _LOCK:
        _CACHE.clear()
