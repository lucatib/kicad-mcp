"""Projects from nothing: a new project (blank or from one of KiCad's templates),
hierarchical sheets, and annotation across the whole hierarchy.

A project is a folder with <name>.kicad_pro, <name>.kicad_sch (the root sheet)
and <name>.kicad_pcb. Templates are KiCad's own (Arduino shields, Raspberry Pi
HATs, Eurocard, ...): their files are copied and renamed, and the project name
inside the schematic is rewritten so annotation and the board link stay intact.
"""

from __future__ import annotations

import json
import re
import shutil
import uuid as uuidlib
from pathlib import Path

from . import cli as kcli
from . import hierarchy, sexpr
from .errors import ToolInputError
from .generator import SchematicBuilder
from .schematic import EDIT_LOCK, StaleSchematicError, current_digest, text_digest, write_checked
from .sexpr import Sym, make

_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._+-]*$")


def template_root(install) -> Path:
    return Path(install.share_dir) / "template"


def list_templates(install) -> list[dict]:
    out = []
    root = template_root(install)
    if not root.is_dir():
        return out
    for d in sorted(p for p in root.iterdir() if p.is_dir()):
        pros = list(d.glob("*.kicad_pro"))
        if not pros:
            continue
        title, about = d.name, ""
        info = d / "meta" / "info.html"
        if info.is_file():
            html = info.read_text(encoding="utf-8", errors="replace")
            m = re.search(r"<title>(.*?)</title>", html, re.S)
            title = m.group(1).strip() if m else title
            body = re.sub(r"<[^>]+>", " ", html.split("</h1>", 1)[-1])
            about = re.sub(r"\s+", " ", body).strip()[:240]
        out.append({"name": d.name, "title": title, "about": about,
                    "has_board": any(d.glob("*.kicad_pcb")), "has_schematic": any(d.glob("*.kicad_sch"))})
    return out


def create_project(install, directory: str | Path, name: str, template: str | None = None,
                   title: str = "", company: str = "", revision: str = "", paper: str = "A4",
                   copper_layers: int = 2, board_size: dict | None = None, overwrite: bool = False) -> dict:
    if not _NAME.match(name):
        raise ToolInputError(f"{name!r} is not a usable project name.",
                             remedy="Letters, digits, space, dot, dash, underscore, plus.")
    folder = Path(directory)
    pro = folder / f"{name}.kicad_pro"
    if pro.exists() and not overwrite:
        raise ToolInputError(f"{pro} already exists.", remedy="Pick another name or folder, or pass overwrite=True.")
    folder.mkdir(parents=True, exist_ok=True)
    if template:
        files = _from_template(install, folder, name, template)
    else:
        files = _blank(install, folder, name, title, company, revision, paper)
    sch = folder / f"{name}.kicad_sch"
    board = folder / f"{name}.kicad_pcb"
    if not board.exists():
        _new_board(board, copper_layers)
        files.append(str(board))
    _title_block(install, sch, board, title, company, revision)
    if board_size:
        from . import board_edit  # noqa: PLC0415
        board_edit.set_outline(board, float(board_size.get("x", 0)), float(board_size.get("y", 0)),
                               float(board_size["width"]), float(board_size["height"]),
                               corner_radius=float(board_size.get("corner_radius", 0)))
    erc = kcli.run_erc(install, sch)
    return {"project": str(pro), "schematic": str(sch), "board": str(board), "template": template,
            "files": sorted(set(files)), "opens_in_kicad": erc["returncode"] in (0, 5) or bool(erc.get("report_file"))}


def _blank(install, folder: Path, name: str, title: str, company: str, rev: str, paper: str) -> list[str]:
    base = template_root(install) / "kicad.kicad_pro"
    data = json.loads(base.read_text(encoding="utf-8")) if base.is_file() else {}
    data.setdefault("meta", {})["filename"] = f"{name}.kicad_pro"
    data.setdefault("meta", {}).setdefault("version", 1)
    pro = folder / f"{name}.kicad_pro"
    pro.write_text(json.dumps(data, indent=2), encoding="utf-8")
    builder = SchematicBuilder(name, paper=paper, title=title or name, rev=rev, company=company)
    builder.version = kcli.schematic_format_version(install)
    sch = builder.write(folder / f"{name}.kicad_sch")
    return [str(pro), str(sch)]


def _from_template(install, folder: Path, name: str, template: str) -> list[str]:
    root = template_root(install)
    src = root / template
    # a template is a folder of KiCad's own, named as list_templates names it: never a path elsewhere
    # (an absolute path or ".." would copy any project folder on disk past the --root limits)
    named = template not in (".", "..") and not any(c in template for c in "/\\:")
    if not named or not src.resolve().is_relative_to(root.resolve()) or not src.is_dir() \
            or not list(src.glob("*.kicad_pro")):
        names = [t["name"] for t in list_templates(install)]
        raise ToolInputError(f"No KiCad template {template!r}.", remedy="Templates: " + ", ".join(names))
    old = next(src.glob("*.kicad_pro")).stem
    files = []
    for item in src.iterdir():
        if item.name == "meta":
            continue
        target = folder / item.name.replace(old, name, 1) if item.name.startswith(old) else folder / item.name
        if item.is_dir():
            shutil.copytree(item, target, dirs_exist_ok=True)
        else:
            shutil.copy2(item, target)
        files.append(str(target))
    pro = folder / f"{name}.kicad_pro"
    data = json.loads(pro.read_text(encoding="utf-8"))
    data.setdefault("meta", {})["filename"] = pro.name
    pro.write_text(json.dumps(data, indent=2), encoding="utf-8")
    for sch in folder.glob("*.kicad_sch"):
        text = sch.read_text(encoding="utf-8")
        text = text.replace(f'(project "{old}"', f'(project "{name}"')
        sch.write_text(text, encoding="utf-8")
    sch = folder / f"{name}.kicad_sch"
    if not sch.is_file():
        builder = SchematicBuilder(name, paper="A4", title=name)
        builder.version = kcli.schematic_format_version(install)
        builder.write(sch)
        files.append(str(sch))
    return files


def _new_board(board: Path, copper_layers: int) -> None:
    from . import pcb_file  # noqa: PLC0415
    pcbnew = pcb_file._pcbnew()
    if copper_layers not in (2, 4, 6, 8, 10, 12, 14, 16, 18, 20, 22, 24, 26, 28, 30, 32):
        raise ToolInputError("copper_layers is an even number from 2 to 32.")
    with pcb_file._LOCK:
        pcb = pcbnew.NewBoard(str(board))
        pcb.SetCopperLayerCount(copper_layers)
        if not pcbnew.SaveBoard(str(board), pcb):
            raise ToolInputError(f"pcbnew could not write {board}.")


def _title_block(install, sch: Path, board: Path, title: str, company: str, rev: str) -> None:
    if not (title or company or rev):
        return
    from . import pcb_file  # noqa: PLC0415
    pcbnew = pcb_file._pcbnew()
    with pcb_file._LOCK:
        pcb = pcbnew.LoadBoard(str(board))
        tb = pcb.GetTitleBlock()
        if title:
            tb.SetTitle(title)
        if company:
            tb.SetCompany(company)
        if rev:
            tb.SetRevision(rev)
        pcbnew.SaveBoard(str(board), pcb)
    tree = sexpr.parse(sch.read_text(encoding="utf-8"))
    block = sexpr.child(tree, "title_block")
    if block is None:
        block = [Sym("title_block")]
        at = next(i for i, n in enumerate(tree) if isinstance(n, list) and n and n[0] == Sym("paper")) + 1
        tree.insert(at, block)
    for key, value in (("title", title), ("company", company), ("rev", rev)):
        if not value:
            continue
        node = sexpr.child(block, key)
        if node is None:
            block.append(make(key, value))
        else:
            node[1] = value
    sch.write_text(sexpr.dumps(tree), encoding="utf-8")


# --- hierarchical sheets ---------------------------------------------------------

DIRECTIONS = ("input", "output", "bidirectional", "tri_state", "passive")


def _font() -> list:
    return make("effects", make("font", make("size", 1.27, 1.27)), make("justify", Sym("left")))


def add_sheet(install, parent: str | Path, name: str, file: str | None = None, x: float = 50.8,
              y: float = 50.8, width: float = 30.48, height: float | None = None,
              pins: list[dict] | None = None, connect: bool = True, sheet_uuid: str | None = None,
              expect: str | None = None) -> dict:
    """A sheet symbol on `parent` pointing at `file` (made when missing, with a
    hierarchical label per pin so sheet pin and label already connect).

    `sheet_uuid` fixes the sheet's uuid (a sheet file written beforehand already
    carries its instance paths); `expect` is the text_digest of `parent` the
    caller read: nothing is written if the file changed since."""
    parent = Path(parent).resolve()
    if not parent.is_file():
        raise ToolInputError(f"No schematic {parent}.")
    file = file or re.sub(r"[^A-Za-z0-9_.-]+", "_", name.lower()) + ".kicad_sch"
    if not file.endswith(".kicad_sch"):
        raise ToolInputError("The sheet file must end in .kicad_sch.")
    pins = pins or []
    for p in pins:
        if p.get("direction", "passive") not in DIRECTIONS:
            raise ToolInputError(f"Pin {p.get('name')!r}: direction {p.get('direction')!r}.",
                                 remedy="Use " + ", ".join(DIRECTIONS) + ".")
    parent_text = parent.read_text(encoding="utf-8")
    loaded = expect or text_digest(parent_text)
    tree = sexpr.parse(parent_text)
    names = {str(sexpr.value(s, "uuid", "")): _sheet_prop(s, "Sheetname") for s in sexpr.children(tree, "sheet")}
    if name in names.values():
        raise ToolInputError(f"{parent.name} already has a sheet named {name!r}.", remedy="Pick another name.")
    place = hierarchy.locate(parent, tree)
    project = place.project
    parent_paths = place.paths or [f"/{sexpr.value(tree, 'uuid', '')}"]
    step = 2.54
    height = height or max(15.24, step * (len(pins) + 2))
    sheet_uuid = sheet_uuid or str(uuidlib.uuid4())
    used_pages = _pages(place.root or parent)
    page = str(max(used_pages, default=1) + 1)
    node = [
        Sym("sheet"), make("at", x, y), make("size", width, height),
        make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")), make("on_board", Sym("yes")),
        make("dnp", Sym("no")), make("fields_autoplaced", Sym("yes")),
        [Sym("stroke"), make("width", 0.1524), make("type", Sym("solid"))],
        [Sym("fill"), [Sym("color"), 0, 0, 0, 0.0]],
        make("uuid", sheet_uuid),
        [Sym("property"), "Sheetname", name, make("at", x, y - 0.7116, 0),
         make("effects", make("font", make("size", 1.27, 1.27)), make("justify", Sym("left"), Sym("bottom")))],
        [Sym("property"), "Sheetfile", file, make("at", x, y + height + 0.5846, 0),
         make("effects", make("font", make("size", 1.27, 1.27)), make("justify", Sym("left"), Sym("top")))],
    ]
    for i, p in enumerate(pins):
        node.append([Sym("pin"), p["name"], Sym(p.get("direction", "passive")),
                     make("at", x, round(y + step * (i + 1), 4), 180), make("uuid", str(uuidlib.uuid4())),
                     _font()])
    node.append([Sym("instances"), [Sym("project"), project,
                                    *[[Sym("path"), pp, make("page", page)] for pp in parent_paths]]])
    wiring = []
    if connect:
        # A short wire out of each sheet pin to a label of its net, so the sheet is joined in.
        for i, p in enumerate(pins):
            py = round(y + step * (i + 1), 4)
            net = p.get("net") or p["name"]
            wiring.append([Sym("wire"), [Sym("pts"), make("xy", x, py), make("xy", round(x - 5.08, 4), py)],
                           [Sym("stroke"), make("width", 0), make("type", Sym("default"))],
                           make("uuid", str(uuidlib.uuid4()))])
            wiring.append([Sym("label"), net, make("at", round(x - 5.08, 4), py, 0),
                           make("fields_autoplaced", Sym("yes")),
                           make("effects", make("font", make("size", 1.27, 1.27)),
                                make("justify", Sym("left"), Sym("bottom"))),
                           make("uuid", str(uuidlib.uuid4()))])
    at = next((i for i, n in enumerate(tree) if isinstance(n, list) and n and n[0] == Sym("sheet_instances")),
              len(tree))
    tree[at:at] = [*wiring, node]
    write_checked(parent, sexpr.dumps(tree), loaded)

    child = parent.parent / file
    created = False
    if not child.exists():
        builder = SchematicBuilder(project, paper="A4", title=name)
        builder.version = kcli.schematic_format_version(install)
        child_tree = builder.build()
        labels = []
        for i, p in enumerate(pins):
            labels.append([Sym("hierarchical_label"), p["name"], make("shape", Sym(p.get("direction", "passive"))),
                           make("at", 25.4, round(25.4 + step * 2 * i, 4), 180), make("fields_autoplaced", Sym("yes")),
                           make("effects", make("font", make("size", 1.27, 1.27)), make("justify", Sym("right"))),
                           make("uuid", str(uuidlib.uuid4()))])
        at = next(i for i, n in enumerate(child_tree) if isinstance(n, list) and n and n[0] == Sym("sheet_instances"))
        child_tree[at:at] = labels
        child.parent.mkdir(parents=True, exist_ok=True)
        try:
            with child.open("x", encoding="utf-8") as fh:  # never over a file made meanwhile
                fh.write(sexpr.dumps(child_tree))
            created = True
        except FileExistsError:
            created = False
    return {"parent": str(parent), "sheet": name, "file": str(child), "created_file": created,
            "uuid": sheet_uuid, "page": page, "pins": [p["name"] for p in pins],
            "instance_paths": [f"{pp}/{sheet_uuid}" for pp in parent_paths]}


def _sheet_prop(sheet, key: str) -> str:
    for p in sexpr.children(sheet, "property"):
        if len(p) > 2 and p[1] == key:
            return str(p[2])
    return ""


def _pages(root: Path) -> list[int]:
    pages = []
    try:
        uses, trees = hierarchy._walk(Path(root))
    except Exception:  # noqa: BLE001
        return pages
    for _, tree in trees.values():
        for sheet in sexpr.children(tree or [], "sheet"):
            for page in sexpr.find_all(sheet, "page"):
                try:
                    pages.append(int(str(page[1])))
                except (ValueError, IndexError):
                    pass
    return pages or [1]


# --- annotation ------------------------------------------------------------------

_REF = re.compile(r"^(#?[A-Za-z_]+[A-Za-z_]*?)(\d+|\?)$")


def annotate(root: str | Path, reset: bool = False, start: int = 1, dry_run: bool = False) -> dict:
    """Give every unannotated symbol (R?, U?) a reference, across the whole hierarchy.

    Numbers continue from the highest used per prefix (from `start` with
    `reset`, which renumbers everything, power symbols excepted). Order: sheet
    by sheet as KiCad walks them, then top to bottom, left to right. Units of
    one part already sharing a reference keep sharing it.
    """
    root = Path(root).resolve()
    uses, trees = hierarchy._walk(root)
    # what each file held when read, so a sheet saved in KiCad meanwhile is not overwritten
    loaded = {key: current_digest(path) for key, (path, tree) in trees.items() if tree is not None}
    if not trees:
        raise ToolInputError(f"Cannot read {root}.")
    project = root.stem
    entries = []  # (order key, file key, symbol node, path node)
    taken: dict[str, set[int]] = {}
    order = list(uses.keys())
    for file_key, (path, tree) in trees.items():
        if tree is None:
            continue
        for symbol in sexpr.children(tree, "symbol"):
            lib_id = str(sexpr.value(symbol, "lib_id", ""))
            at = sexpr.values(symbol, "at") or [0, 0]
            for proj in sexpr.children(sexpr.child(symbol, "instances") or [], "project"):
                for pnode in sexpr.children(proj, "path"):
                    ref = str(sexpr.value(pnode, "reference", ""))
                    m = _REF.match(ref)
                    if not m:
                        continue
                    prefix, num = m.group(1), m.group(2)
                    power = prefix.startswith("#")
                    sheet_path = str(pnode[1])
                    if num != "?" and not (reset and not power):
                        taken.setdefault(prefix, set()).add(int(num))
                        continue
                    if power and num != "?":
                        continue
                    pos = order.index(file_key) if file_key in order else len(order)
                    entries.append(((pos, sheet_path, float(at[1]), float(at[0])), path, symbol, pnode, prefix,
                                    str(sexpr.value(symbol, "uuid", "")), lib_id))
    entries.sort(key=lambda e: e[0])
    changes = []
    shared: dict[tuple, str] = {}
    for key, path, symbol, pnode, prefix, uid, lib_id in entries:
        old = str(sexpr.value(pnode, "reference", ""))
        group = (str(pnode[1]), lib_id, old) if not old.endswith("?") else None
        if group and group in shared:
            new = shared[group]
        else:
            used = taken.setdefault(prefix, set())
            n = max(start, 1)
            while n in used:
                n += 1
            used.add(n)
            width = 2 if prefix.startswith("#") else 0
            new = f"{prefix}{n:0{width}d}"
            if group:
                shared[group] = new
        sexpr.child(pnode, "reference")[1] = new
        for prop in sexpr.children(symbol, "property"):
            if len(prop) > 2 and prop[1] == "Reference":
                prop[2] = new
        changes.append({"file": Path(path).name, "sheet_path": str(pnode[1]), "from": old, "to": new})
    if not dry_run:
        touched = {c["file"] for c in changes}
        to_write = [(key, path, tree) for key, (path, tree) in trees.items()
                    if tree is not None and Path(path).name in touched]
        # check every sheet before writing any, so a changed one leaves the project as it was
        with EDIT_LOCK:
            stale = [Path(path).name for key, path, _ in to_write if current_digest(path) != loaded[key]]
            if stale:
                raise StaleSchematicError(f"{', '.join(stale)} changed on disk after annotation read the "
                                          "project; nothing was written.")
            for key, path, tree in to_write:
                write_checked(path, sexpr.dumps(tree), loaded[key])
    return {"root": str(root), "project": project, "annotated": len(changes), "changes": changes[:300],
            "dry_run": dry_run}
