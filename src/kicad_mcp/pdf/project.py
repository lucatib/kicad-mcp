"""Recognised pages (recognise.Circuit) to a KiCad project on disk, checked and reported.

Shared by import_pdf and the image importers: whatever read the pages, the
project, its symbol library, the netlist check and the report are written here.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path
from uuid import uuid4

from .. import cli, sexpr
from ..errors import ToolInputError
from ..orcad.importer import _erc, _project_json, compare
from ..orcad.to_kicad import uid
from ..sexpr import make
from . import recognise
from .recognise import Circuit
from .to_kicad import Frame, Library, SheetWriter, designators, kicad_ref, pins_apart

CAP = 50


def out_dir(src: Path, output_dir, project_name: str | None, overwrite: bool) -> tuple[str, Path]:
    """The project's name and folder, refusing a folder that is not empty unless `overwrite`."""
    name = re.sub(r"[^A-Za-z0-9_\-.]+", "_", project_name or src.stem).strip("_") or "pdf"
    out = Path(output_dir).expanduser() if output_dir else src.parent / f"{name}_kicad"
    if out.exists() and any(out.iterdir()) and not overwrite:
        raise ToolInputError(f"{out} is not empty.", remedy="Pass overwrite=True, or another output_dir.")
    return name, out


def place(install, circuits: list[Circuit], *, source: Path, mode: str, project: str | None, output_dir,
          project_name: str | None, overwrite: bool, net_scope: str, skipped: list[dict], extra: dict | None = None,
          expected: dict[str, set[tuple[str, str]]] | None = None, **words) -> dict:
    """Write the pages where `mode` says (pdf.target): a new project, or new sheets of an existing one."""
    from . import target

    explicit = output_dir is not None or project_name is not None
    t = target.resolve(install, mode, project, len(circuits), explicit)
    extra = {**(extra or {}), "target_reason": t.reason}
    if t.mode == "add":
        if explicit:
            extra["ignored"] = "output_dir and project_name are for mode 'new'."
        return add_pages(install, circuits, source=source, root=t.root, net_scope=net_scope, skipped=skipped,
                         extra=extra, expected=expected, open_in_kicad=t.reason != "asked",
                         **words)
    name, out = out_dir(source, output_dir, project_name, overwrite)
    return write_project(install, circuits, source=source, out=out, name=name, net_scope=net_scope,
                         overwrite=overwrite, skipped=skipped, extra={"mode_used": "new", **extra}, expected=expected,
                         **words)


def write_project(install, circuits: list[Circuit], *, source: Path, out: Path, name: str, net_scope: str,
                  overwrite: bool, skipped: list[dict], extra: dict | None = None,
                  expected: dict[str, set[tuple[str, str]]] | None = None,
                  report_name: str = "import_report.json", origin: str = "a PDF schematic",
                  check_note: str = "KiCad's netlist of the written files against the one read from the page's "
                                    "geometry: it shows the writing is faithful, not that the reading is.") -> dict:
    """Write the project for `circuits` into `out` and return the report (also written as `report_name`).

    The netlist check compares KiCad's netlist of the written files with `expected`, by default the
    netlist the circuits' own geometry gives.
    """
    src = source
    out.mkdir(parents=True, exist_ok=True)
    version = cli.schematic_format_version(install)
    refs, groups, renamed = designators(circuits)
    pages_of = defaultdict(set)
    for k, c in enumerate(circuits):
        for n in c.names:
            pages_of[n.name].add(k)
    shared = {n for n, ks in pages_of.items() if len(ks) > 1} if net_scope == "global" else set()
    apart = pins_apart(circuits, refs, groups, shared) if expected is None else []
    lib = Library(name, origin=origin)
    frames = {}
    for c in circuits:
        frame = Frame(c)
        frames[id(c)] = frame
        frames.update({id(p): frame for p in c.parts})
    root_uuid = uid("pdf-root", name)
    writer = SheetWriter(lib, name, root_uuid, version, shared, frames)
    root_file = out / f"{name}.kicad_sch"
    files = []
    if len(circuits) == 1:
        c = circuits[0]
        doc = writer.page_doc(c, groups, refs, None, name, f"{src.name}, page {c.page.number}")
        root_file.write_text(sexpr.dumps(doc), encoding="utf-8")
        files.append(root_file.name)
    else:
        sheets = []
        for k, c in enumerate(circuits):
            fname = f"page{c.page.number}.kicad_sch"
            sheet_uuid = uid("pdf-sheet", name, c.page.number)
            doc = writer.page_doc(c, groups, refs, sheet_uuid, f"Page {c.page.number}", f"{src.name}, page {c.page.number}")
            (out / fname).write_text(sexpr.dumps(doc), encoding="utf-8")
            files.append(fname)
            x, y = 25.4 + (k % 4) * 63.5, 38.1 + (k // 4) * 38.1
            font = make("effects", make("font", make("size", 1.27, 1.27)), [sexpr.sym("justify"), sexpr.sym("left"), sexpr.sym("bottom")])
            sheets.append(make(
                "sheet", make("at", x, y), make("size", 50.8, 25.4), make("exclude_from_sim", sexpr.sym("no")),
                make("in_bom", sexpr.sym("yes")), make("on_board", sexpr.sym("yes")), make("dnp", sexpr.sym("no")),
                make("stroke", make("width", 0.1524), make("type", sexpr.sym("solid"))),
                make("fill", make("color", 0, 0, 0, 0)), make("uuid", sheet_uuid),
                make("property", "Sheetname", f"Page {c.page.number}", make("at", x, y - 0.7, 0), font),
                make("property", "Sheetfile", fname, make("at", x, y + 26, 0), font),
                make("instances", make("project", name, make("path", f"/{root_uuid}", make("page", str(k + 2))))),
            ))
        root = make("kicad_sch", make("version", version), make("generator", "kicad_mcp"),
                    make("generator_version", "10.0"), make("uuid", root_uuid), make("paper", "A4"),
                    make("title_block", make("title", name), make("comment", 1, f"Read from {src.name}")),
                    make("lib_symbols"))
        root += sheets
        root.append(make("sheet_instances", make("path", "/", make("page", "1"))))
        root_file.write_text(sexpr.dumps(root), encoding="utf-8")
    (out / f"{name}.kicad_sym").write_text(lib.library_text(), encoding="utf-8")
    (out / "sym-lib-table").write_text(
        f'(sym_lib_table\n\t(version 7)\n\t(lib (name "{name}") (type "KiCad") (uri "${{KIPRJMOD}}/{name}.kicad_sym") '
        f'(options "") (descr "Symbols drawn from {src.name}"))\n)\n', encoding="utf-8")
    pro = out / f"{name}.kicad_pro"
    if not pro.exists() or overwrite:
        pro.write_text(_project_json(name), encoding="utf-8")

    # check: what KiCad reads from the written project against what was read from the page
    drawn = _renamed(expected, circuits, refs) if expected is not None else \
        recognise.netlist(circuits, {k: _base(v) for k, v in refs.items()}, shared)
    check = _check(install, root_file, drawn)
    erc = _erc(install, root_file)

    doubts = [dict(page=c.page.number, **w) for c in circuits for w in c.warnings] + apart
    report = {
        "source": str(src),
        "project": str(pro),
        "schematic": str(root_file),
        "symbol_library": str(out / f"{name}.kicad_sym"),
        "pages": [{"page": c.page.number, "file": f, "grid_mm": round(c.grid, 4), "parts": len(c.parts),
                   "wires": len(c.wires), "net_names": len(c.names),
                   "power_symbols": sum(1 for n in c.names if n.kind == "power"),
                   "no_connects": len(c.no_connects), "texts_left_as_notes": len(c.notes),
                   "wire_colour": "found" if _coloured(c) else c.wires_by or "none (wires told apart by the grid)"}
                  for c, f in zip(circuits, files if len(circuits) > 1 else files * 1)],
        "pages_skipped": skipped,
        "components": len(groups),
        "symbols": len([n for n in lib.nodes if not n.startswith("PWR_")]),
        "nets_shared_across_pages": sorted(shared)[:CAP] if len(circuits) > 1 else [],
        "net_scope": net_scope,
        "aligned": check.get("mismatches") == 0 and "error" not in check,
        "netlist_check": {**check, "issues": check.get("issues", [])[:CAP],
                          "note": check_note},
        "erc": erc,
        "assumed_power_sources": sorted(writer.power_sources)[:CAP],
        "to_review": {
            "designators_given": renamed[:CAP],
            "doubts": doubts[:CAP],
            "doubts_by_kind": dict(Counter(d["kind"] for d in doubts)),
            "parts_without_value": sorted({refs[id(p)] for c in circuits for p in c.parts if not p.value})[:CAP],
        },
        "limits": [
            "Pins hidden on the page (supply pins KiCad and others leave undrawn) are not in the result.",
            "Pin numbers a page does not print are guessed (1, 2, ... in drawing order); polarity may be wrong.",
            "Footprints are not in a schematic PDF; assign them in KiCad.",
            "In a new project, the first PDF power symbol on each named rail is treated as a power source for ERC; "
            "the PDF cannot establish that the rail is actually driven, so verify assumed_power_sources.",
        ],
    }
    report.update(extra or {})
    (out / report_name).write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    report["report_file"] = str(out / report_name)
    return report


def _check(install, root_file: Path, drawn: dict, only: set[str] | None = None) -> dict:
    """KiCad's netlist of the project at `root_file` against `drawn`; with `only`, on those parts' pins alone."""
    from ..altium.verify import schematic_pin_nets
    try:
        kicad = {n: {p for p in pins if not p[0].startswith("#") and (only is None or p[0] in only)}
                 for n, pins in schematic_pin_nets(install, root_file).items()}
        kicad = {n: pins for n, pins in kicad.items() if pins}
        check = compare(drawn, kicad)
        return {"drawn_nets": check.pop("orcad_nets"), **check,
                "issues": [{("drawn_net" if k == "orcad_net" else k): v for k, v in i.items()} for i in check["issues"]]}
    except cli.CliError as exc:
        return {"error": str(exc)}


def add_pages(install, circuits: list[Circuit], *, source: Path, root: Path, net_scope: str, skipped: list[dict],
              extra: dict | None = None, expected: dict[str, set[tuple[str, str]]] | None = None,
              open_in_kicad: bool = False, origin: str = "a PDF schematic", check_note: str | None = None) -> dict:
    """Add each recognised page to the project whose root schematic is `root`, as a new sheet under it.

    Designators the project already uses are moved; supply symbols join the project's supplies by name;
    with net_scope 'global' every net label is a global label. Symbols go to `<project>_imported`, a
    project library. The root is written last, and only if it still holds what was read: otherwise
    the sheet files, the library and its table are put back as they were. Returns the report (no
    report file is left in the user's project).
    """
    from .. import hierarchy, library, notify
    from .. import project as kproject
    from ..schematic import EDIT_LOCK, current_digest, text_digest

    src, root = source, Path(root)
    folder, pro = root.parent, root.with_suffix(".kicad_pro")
    name = pro.stem
    version = cli.schematic_format_version(install)
    with EDIT_LOCK:
        root_text = root.read_text(encoding="utf-8")
        digest = text_digest(root_text)
        root_tree = sexpr.parse(root_text)
        root_uuid = str(sexpr.value(root_tree, "uuid", ""))
        _, trees = hierarchy._walk(root)
        taken: set[str] = set()
        for _, tree in trees.values():
            taken |= hierarchy.symbol_references(tree or [], name)
        refs, groups, renamed = designators(circuits, taken)
        shared = {n.name for c in circuits for n in c.names if n.kind != "power"} if net_scope == "global" else set()
        apart = pins_apart(circuits, refs, groups, shared) if expected is None else []

        nick = f"{name}_imported"
        lib_path, table_path = folder / f"{nick}.kicad_sym", folder / "sym-lib-table"
        lib_before, table_before = library._read(lib_path), library._read(table_path)
        lib_tree = sexpr.parse(lib_before) if lib_before else None
        lib = Library(nick, origin=origin, reserved={str(n[1]) for n in sexpr.children(lib_tree or [], "symbol") if len(n) > 1})
        frames = {}
        for c in circuits:
            frame = Frame(c)
            frames[id(c)] = frame
            frames.update({id(p): frame for p in c.parts})
        writer = SheetWriter(lib, name, root_uuid, version, shared, frames, drive_power_nets=False)
        writer.pwr = max((int(m.group(1)) for r in taken if (m := re.fullmatch(r"#PWR0*(\d+)", r))), default=0)

        names = {kproject._sheet_prop(sh, "Sheetname") for sh in sexpr.children(root_tree, "sheet")}
        plans = []
        for c in circuits:
            label = src.stem if len(circuits) == 1 else f"{src.stem} p{c.page.number}"
            sheet_name, k = label, 1
            while sheet_name in names:
                k += 1
                sheet_name = f"{label} {k}"
            names.add(sheet_name)
            stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", sheet_name).strip("_") or "imported"
            file = folder / f"{stem}.kicad_sch"
            k = 1
            while file.exists() or any(file == q["file"] for q in plans):
                k += 1
                file = folder / f"{stem}_{k}.kicad_sch"
            sheet_uuid = str(uuid4())
            doc = writer.page_doc(c, groups, refs, sheet_uuid, sheet_name, f"{src.name}, page {c.page.number}")
            plans.append({"name": sheet_name, "file": file, "uuid": sheet_uuid, "doc": doc, "circuit": c})

        # where the sheet symbols go: right of everything on the root
        xs = [float(a[1]) for a in sexpr.find_all(root_tree, "at") if len(a) > 2 and isinstance(a[1], (int, float))]
        x0 = round((max(xs, default=0) + 25.4) / 2.54) * 2.54
        created, added = [], []
        try:
            for q in plans:
                with q["file"].open("x", encoding="utf-8") as fh:
                    fh.write(sexpr.dumps(q["doc"]))
                created.append(q["file"])
            if lib_tree is None:
                lib_path.write_text(lib.library_text(), encoding="utf-8")
            else:
                lib_tree += [lib.nodes[k] for k in sorted(lib.nodes)]
                lib_path.write_text(sexpr.dumps(lib_tree), encoding="utf-8")
            own = {str(sexpr.value(n, "name")) for n in sexpr.children(sexpr.parse(table_before), "lib")} \
                if table_before else set()
            if nick not in own:
                table_path.write_bytes(library._with_entry(table_before, [
                    make("name", nick), make("type", "KiCad"), make("uri", f"${{KIPRJMOD}}/{nick}.kicad_sym"),
                    make("options", ""), make("descr", f"Symbols drawn from {src.name}")]).encode("utf-8"))
            for k, q in enumerate(plans):
                out = kproject.add_sheet(install, root, q["name"], file=q["file"].name, x=x0, y=25.4 + k * 38.1,
                                         width=50.8, height=25.4, sheet_uuid=q["uuid"], expect=digest)
                digest = current_digest(root)
                added.append(out)
        except BaseException:
            for f in created:
                f.unlink(missing_ok=True)
            for path, before in ((lib_path, lib_before), (table_path, table_before)):
                if before is None:
                    path.unlink(missing_ok=True)
                else:
                    path.write_bytes(before.encode("utf-8"))
            if added and current_digest(root) == digest:
                root.write_text(root_text, encoding="utf-8")
            raise

    new_refs = {kicad_ref(r)[0] for r in refs.values()}
    drawn = _renamed(expected, circuits, refs) if expected is not None else \
        recognise.netlist(circuits, {k: _base(v) for k, v in refs.items()}, shared)
    check = _check(install, root, drawn, only=new_refs)
    erc = _erc(install, root)
    doubts = [dict(page=c.page.number, **w) for c in circuits for w in c.warnings] + apart
    message = (f"{len(plans)} sheet(s) were added to {root.name}. If the schematic is open in KiCad, "
               "use File > Revert there to see them (changes not saved in KiCad before the import are lost "
               "by reverting: save in KiCad first next time).")
    report = {
        "mode_used": "add",
        "source": str(src),
        "project": str(pro),
        "schematic": str(root),
        "sheets": [{"name": q["name"], "file": str(q["file"]), "page": a["page"]} for q, a in zip(plans, added)],
        "symbol_library": str(lib_path),
        "pages": [{"page": c.page.number, "file": q["file"].name, "grid_mm": round(c.grid, 4), "parts": len(c.parts),
                   "wires": len(c.wires), "net_names": len(c.names),
                   "power_symbols": sum(1 for n in c.names if n.kind == "power"),
                   "no_connects": len(c.no_connects), "texts_left_as_notes": len(c.notes)}
                  for q in plans for c in [q["circuit"]]],
        "pages_skipped": skipped,
        "components": len(groups),
        "symbols": len([n for n in lib.nodes if not n.startswith("PWR_")]),
        "net_scope": net_scope,
        "aligned": check.get("mismatches") == 0 and "error" not in check,
        "netlist_check": {**check, "issues": check.get("issues", [])[:CAP],
                          "note": check_note or "KiCad's netlist of the whole project, on the added parts' pins only, against "
                                  "the one read from the page: it shows the writing is faithful, not that the "
                                  "reading is."},
        "erc": erc,
        "to_review": {
            "designators_given": renamed[:CAP],
            "doubts": doubts[:CAP],
            "doubts_by_kind": dict(Counter(d["kind"] for d in doubts)),
            "parts_without_value": sorted({refs[id(p)] for c in circuits for p in c.parts if not p.value})[:CAP],
        },
        "limits": [
            "Pins hidden on the page (supply pins KiCad and others leave undrawn) are not in the result.",
            "Pin numbers a page does not print are guessed (1, 2, ... in drawing order); polarity may be wrong.",
            "Footprints are not in a schematic; assign them in KiCad.",
            "The added sheets join the project through supply symbols and global labels only: local labels "
            "of the project's sheets do not reach them (KiCad's rule).",
        ],
        "kicad_reload": {"message": message,
                         "alert_shown": notify.show("KiCad MCP: reload the schematic", message) if open_in_kicad
                         else False},
    }
    report.update(extra or {})
    return report


def _base(ref: str) -> str:
    return kicad_ref(ref)[0]


def _renamed(expected: dict[str, set[tuple[str, str]]], circuits: list[Circuit], refs: dict[int, str]) -> dict:
    """A supplied pin list with the designators the parts ended up with: it was made before clashes were resolved."""
    now: dict[str, str] = {}
    parts = [p for c in circuits for p in c.parts if p.ref]
    for p in parts:
        now.setdefault(p.ref, _base(refs[id(p)]))
    for p in parts:
        now.setdefault(_base(p.ref), _base(refs[id(p)]))
    return {net: {(now.get(ref, ref), pin) for ref, pin in pins} for net, pins in expected.items()}


def _coloured(c) -> bool:
    return len({s.color for s in c.page.strokes}) > 1
