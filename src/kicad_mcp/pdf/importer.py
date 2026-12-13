"""import_pdf: a schematic printed to PDF, by any CAD program, to a KiCad project.

A PDF keeps only what was drawn: strokes and text. recognise.py rebuilds the
circuit from them (parts, pins, wires, net names); to_kicad.py writes it. The
check afterwards compares KiCad's netlist of the written project with the
netlist read off the page's geometry, so it proves the writing, not the
reading: a pin the reader missed is missing from both. What the reader was
unsure of is listed in the report for a person to look at.
"""

from __future__ import annotations

import json
import re
from collections import Counter, defaultdict
from pathlib import Path

from .. import cli, sexpr
from ..errors import ToolInputError
from ..orcad.importer import _erc, _project_json, compare
from ..orcad.to_kicad import uid
from ..sexpr import make
from . import reader, recognise
from .to_kicad import Frame, Library, SheetWriter, designators

CAP = 50


def convert(install, source: str | Path, output_dir: str | Path | None = None, project_name: str | None = None,
            overwrite: bool = False, pages: list[int] | None = None, net_scope: str = "global") -> dict:
    src = Path(source).expanduser()
    if not src.is_file() or src.suffix.lower() != ".pdf":
        raise ToolInputError(f"No PDF at {src}.", remedy="Pass the path of a .pdf file.")
    if net_scope not in ("global", "page"):
        raise ToolInputError(f"net_scope must be 'global' or 'page', not {net_scope!r}.")
    name = re.sub(r"[^A-Za-z0-9_\-.]+", "_", project_name or src.stem).strip("_") or "pdf"
    out = Path(output_dir).expanduser() if output_dir else src.parent / f"{name}_kicad"
    if out.exists() and any(out.iterdir()) and not overwrite:
        raise ToolInputError(f"{out} is not empty.", remedy="Pass overwrite=True, or another output_dir.")

    read = reader.read(src, pages)
    circuits, skipped = [], []
    for page in read:
        if not page.strokes and page.images:
            skipped.append({"page": page.number, "why": "a scanned image: there are no lines to read"})
            continue
        try:
            circuits.append(recognise.recognise(page))
        except recognise.NotASchematic:
            skipped.append({"page": page.number, "why": "no wiring found"})
    if not circuits:
        scanned = any("scanned" in s["why"] for s in skipped)
        raise ToolInputError(
            f"No schematic could be read from {src.name}: " + "; ".join(f"page {s['page']}: {s['why']}" for s in skipped),
            remedy="This needs a PDF the CAD program printed itself (vector), not a scan." if scanned
            else "Check that the PDF is a schematic.")

    out.mkdir(parents=True, exist_ok=True)
    version = cli.schematic_format_version(install)
    refs, groups, renamed = designators(circuits)
    pages_of = defaultdict(set)
    for k, c in enumerate(circuits):
        for n in c.names:
            pages_of[n.name].add(k)
    shared = {n for n, ks in pages_of.items() if len(ks) > 1} if net_scope == "global" else set()
    lib = Library(name)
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
    from ..altium.verify import schematic_pin_nets
    drawn = recognise.netlist(circuits, {k: _base(v) for k, v in refs.items()}, shared)
    try:
        kicad = {n: {p for p in pins if not p[0].startswith("#")} for n, pins in schematic_pin_nets(install, root_file).items()}
        check = compare(drawn, kicad)
        check = {"drawn_nets": check.pop("orcad_nets"), **check,
                 "issues": [{("drawn_net" if k == "orcad_net" else k): v for k, v in i.items()} for i in check["issues"]]}
    except cli.CliError as exc:
        check = {"error": str(exc)}
    erc = _erc(install, root_file)

    doubts = [dict(page=c.page.number, **w) for c in circuits for w in c.warnings]
    report = {
        "source": str(src),
        "project": str(pro),
        "schematic": str(root_file),
        "symbol_library": str(out / f"{name}.kicad_sym"),
        "pages": [{"page": c.page.number, "file": f, "grid_mm": round(c.grid, 4), "parts": len(c.parts),
                   "wires": len(c.wires), "net_names": len(c.names),
                   "power_symbols": sum(1 for n in c.names if n.kind == "power"),
                   "no_connects": len(c.no_connects), "texts_left_as_notes": len(c.notes),
                   "wire_colour": "found" if _coloured(c) else "none (wires told apart by the grid)"}
                  for c, f in zip(circuits, files if len(circuits) > 1 else files * 1)],
        "pages_skipped": skipped,
        "components": len(groups),
        "symbols": len([n for n in lib.nodes if not n.startswith("PWR_")]),
        "nets_shared_across_pages": sorted(shared)[:CAP] if len(circuits) > 1 else [],
        "net_scope": net_scope,
        "aligned": check.get("mismatches") == 0 and "error" not in check,
        "netlist_check": {**check, "issues": check.get("issues", [])[:CAP],
                          "note": "KiCad's netlist of the written files against the one read from the page's "
                                  "geometry: it shows the writing is faithful, not that the reading is."},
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
            "Footprints are not in a schematic PDF; assign them in KiCad.",
        ],
    }
    (out / "import_report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    report["report_file"] = str(out / "import_report.json")
    return report


def _base(ref: str) -> str:
    m = re.fullmatch(r"([A-Z]+\d+)[A-Z]", ref)
    return m.group(1) if m else ref


def _coloured(c) -> bool:
    return len({s.color for s in c.page.strokes}) > 1
