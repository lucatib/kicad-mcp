"""import_altium: loose Altium files to a KiCad project whose sides already agree.

The pipeline reads every .SchDoc and the .PcbDoc, rebuilds the sheet
hierarchy, has kicad-cli convert the board, re-links each footprint to its
symbol by Altium UniqueId, writes the schematic, renames board nets to the
schematic's names, and then lets KiCad itself judge the result: the netlist
compared with the board's pads, and DRC's schematic parity. The project is
always written; what the Altium files disagree on is reported, never fixed.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import statistics
from dataclasses import dataclass
from pathlib import Path

from .. import cli
from ..errors import KicadMcpError, ToolInputError
from . import board as bd
from . import design as dz
from . import geometry, milling, model, outline, pcbdoc, records, sheets, symbols, variants, verify

SUMMARY_CAP = 50


def _gather(sources) -> tuple[list[Path], Path | None, Path | None, list[dict]]:
    items = [sources] if isinstance(sources, (str, Path)) else list(sources or [])
    files: list[Path] = []
    for raw in items:
        p = Path(raw)
        if p.is_dir():
            files += sorted(f for f in p.iterdir() if f.is_file())
        elif p.is_file():
            files.append(p)
        else:
            raise ToolInputError(f"Not found: {p}", remedy="Pass a folder or Altium files that exist.")
    by_kind: dict[str, list[Path]] = {".schdoc": [], ".pcbdoc": [], ".prjpcb": []}
    for f in files:
        if f.suffix.lower() in by_kind:
            by_kind[f.suffix.lower()].append(f)
    if not by_kind[".schdoc"] and not by_kind[".pcbdoc"]:
        raise ToolInputError("No .SchDoc or .PcbDoc among the sources.",
                             remedy="Pass the folder holding the Altium files, or the files themselves.")
    panels = []
    boards = []
    for path in by_kind[".pcbdoc"]:
        panel = records.panel_info(path)
        if panel:
            panels.append(panel)
        else:
            boards.append(path)
    by_kind[".pcbdoc"] = boards
    for kind, label in ((".pcbdoc", "board"), (".prjpcb", "project")):
        if len(by_kind[kind]) > 1:
            names = ", ".join(f.name for f in by_kind[kind])
            raise ToolInputError(f"More than one {label} file: {names}.",
                                 remedy=f"Pass only the {label} to import (e.g. list the files instead "
                                        "of the folder).")
    board = by_kind[".pcbdoc"][0] if by_kind[".pcbdoc"] else None
    prj = by_kind[".prjpcb"][0] if by_kind[".prjpcb"] else None
    return by_kind[".schdoc"], board, prj, panels


def _default_name(sheet_list: list[model.Sheet], board: Path | None, prj: Path | None) -> str:
    if prj is not None:
        return prj.stem
    if board is not None:
        return board.stem
    referenced = {dz._key(s.file_name) for sh in sheet_list for s in sh.sheet_symbols}
    roots = sorted(s.stem for s in sheet_list if dz._key(s.path.name) not in referenced)
    return (roots or sorted(s.stem for s in sheet_list))[0]


def _cap(items: list) -> dict:
    out = {"count": len(items), "items": items[:SUMMARY_CAP]}
    if len(items) > SUMMARY_CAP:
        out["hint"] = f"{len(items) - SUMMARY_CAP} more in import_report.json"
    return out


def _project_file(path: Path, design: dz.Design, variant_names: list[tuple[str, str]]) -> None:
    sheets_list = [[n.kicad_uuid, n.name or (n.sheet.stem if n.sheet else "")]
                   for n in design.root.walk() if n is not design.root]
    data = {"meta": {"filename": path.name, "version": 3},
            "schematic": {"page_layout_descr_file": sheets.DRAWING_SHEET,
                          "variants": [{"name": n, **({"description": d} if d and d != n else {})}
                                       for n, d in variant_names]},
            "sheets": [[design.root_uuid, "Root"]] + sheets_list}
    classes = sorted({prop.text("TEXT") for node in design.nodes() for _, prop in node.sheet.classes})
    if classes:
        data["net_settings"] = {"classes": [{"name": c} for c in sorted({"Default", *classes})]}
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _disagreements(design: dz.Design, refs: dict, board_issues: list[dict], footprints_by_ref: dict,
                   joins, has_board: bool) -> list[dict]:
    """What the Altium schematic and board already disagree on."""
    out: list[dict] = []
    sch_by_ref: dict[str, tuple[dz.SheetNode, model.Part]] = {}
    for node in design.nodes():
        for part in node.sheet.parts:
            ref = refs.get((node.kicad_path, part.uid), part.designator)
            sch_by_ref.setdefault(ref, (node, part))
    moved: set[str] = set()
    for issue in board_issues:
        ref = issue["ref"]
        if issue["kind"] == "no_schematic_part" and ref in sch_by_ref:
            node, part = sch_by_ref[ref]
            out.append({"kind": "moved_sheet", "ref": ref,
                        "board": {"sheet": issue["board_sheet"], "id": issue["id"]},
                        "schematic": {"sheet": node.human_path, "id": part.uid}})
            moved.add(ref)
        else:
            entry = {"kind": "board_only", "ref": ref}
            if "id" in issue:
                entry["id"] = issue["id"]
            out.append(entry)
    if has_board:
        linked = {p.id_path for _, p in joins if p is not None}
        for node in design.nodes():
            for part in node.sheet.parts:
                key = (part.uid,) if design.flat else node.id_path + (part.uid,)
                ref = refs.get((node.kicad_path, part.uid), part.designator)
                if key in linked or ref in moved or not ref or ref.startswith("#") or ref.endswith("?"):
                    continue
                if part.part_count > 1 and any(
                        ((u.uid,) if design.flat else node.id_path + (u.uid,)) in linked
                        for u in node.sheet.parts
                        if u.designator == part.designator and u.libref == part.libref):
                    continue  # another unit of the same part carries the footprint
                out.append({"kind": "schematic_only", "ref": ref, "sheet": node.human_path})
        for fp, part in joins:
            if part is None:
                continue
            found = design.part_paths.get(part.id_path)
            if found is None:
                continue
            _, sch_part = found
            if sch_part.value and fp.value and sch_part.value != fp.value:
                out.append({"kind": "value_differs", "ref": fp.ref, "board": fp.value,
                            "schematic": sch_part.value})
            sch_fp = sch_part.footprints[0] if sch_part.footprints else ""
            if sch_fp and part.pattern and sch_fp.lower() != part.pattern.lower():
                out.append({"kind": "footprint_differs", "ref": fp.ref, "board": part.pattern,
                            "schematic": sch_fp})
    # A reference is duplicated when two different components show it; the
    # units of one multi-part component share theirs by design.
    owners: dict[str, set] = {}
    for node in design.nodes():
        for part in node.sheet.parts:
            ref = refs.get((node.kicad_path, part.uid), part.designator)
            if not ref or ref.startswith("#"):
                continue
            owner = (node.kicad_path, part.designator, part.libref) if part.part_count > 1 \
                else (node.kicad_path, part.uid)
            owners.setdefault(ref, set()).add(owner)
    for ref, who in sorted(owners.items()):
        if ref.endswith("?"):
            # "R?" is Altium's (and KiCad's) mark of a part never annotated:
            # not a duplicate, and nothing on the board can match it.
            out.append({"kind": "not_annotated", "ref": ref, "count": len(who),
                        "note": "run Annotate in Altium or KiCad; these parts link to nothing yet"})
        elif len(who) > 1:
            out.append({"kind": "duplicate_reference", "ref": ref, "count": len(who)})
    return out


def _unpaired(disagreements: list[dict], board_refs: set[str]) -> set[str]:
    """References on one side only: their pins are not a difference between the nets."""
    twice = {d["ref"] for d in disagreements if d["kind"] == "duplicate_reference"}
    return {d["ref"] for d in disagreements if d["kind"] in ("board_only", "schematic_only")
            or d["kind"] == "moved_sheet" and d["ref"] in twice
            or d["kind"] == "not_annotated" and d["ref"] not in board_refs}


def _aligned(net_check: dict, parity: dict, issues: list[dict], footprints: int) -> bool | None:
    if not footprints:
        return None  # a board with only its outline: nothing to align yet
    return (not net_check["topology_differences"] and not parity["unexplained"]
            and not parity.get("error")
            and not any(i["kind"] in ("repeat_channel", "missing_sheet") for i in issues))


@dataclass(frozen=True)
class Inputs:
    """Sources read and the output folder approved, before kicad-cli is needed."""

    sch_files: list[Path]
    board_file: Path | None
    prj: Path | None
    sheet_list: list[model.Sheet]
    name: str
    out: Path
    production_panels: list[dict]


def check_inputs(sources, output_dir: str | None = None, project_name: str | None = None,
                 overwrite: bool = False) -> Inputs:
    """Everything that can refuse the import without KiCad, so a bad call says
    what is wrong with it even where KiCad is not installed."""
    sch_files, board_file, prj, panels = _gather(sources)
    sheet_list = []
    for f in sch_files:
        try:
            sheet_list.append(model.load_sheet(f))
        except ToolInputError:
            raise
        except Exception as exc:  # noqa: BLE001 - name the file that broke
            raise ToolInputError(f"Could not read {f.name}: {exc}",
                                 remedy="Check it is a .SchDoc saved by Altium Designer.") from exc
    if not sch_files and not board_file:
        return Inputs([], None, prj, [], "", Path(output_dir or "."), panels)
    # a file name, never a path: "../x" would put the project outside the source folder
    name = re.sub(r"[\\/:]+", "_", project_name or _default_name(sheet_list, board_file, prj))
    name = name.lstrip("._ ").strip() or "altium"
    first = (sch_files or [board_file])[0]
    out = Path(output_dir) if output_dir else first.parent / f"{name}_kicad"
    if out.exists() and any(out.iterdir()) and not overwrite:
        raise ToolInputError(f"{out} already exists and is not empty.",
                             remedy="Pass another output_dir, or overwrite=True to write over it.")
    return Inputs(sch_files, board_file, prj, sheet_list, name, out, panels)


def import_altium(install, sources, output_dir: str | None = None, project_name: str | None = None,
                  overwrite: bool = False) -> dict:
    return convert(install, check_inputs(sources, output_dir, project_name, overwrite))


class ImportFailedError(KicadMcpError):
    """The import stopped partway; the output folder was left as it was."""


#: Files every import writes besides those its report lists (older reports
#: did not list them).
_ALWAYS_WRITTEN = ("import_report.json", "parity.json", sheets.DRAWING_SHEET)


def convert(install, inputs: Inputs) -> dict:
    """Build the project in a staging folder and move it into place only when complete.

    A failure at any step removes the staging folder and leaves the output
    folder exactly as it was -- absent, or holding the previous import -- so
    nothing half-written is left for the next run to trip over.
    """
    if not inputs.sch_files and not inputs.board_file:
        return {"project": None, "production_panels": inputs.production_panels,
                "note": "Only production panels supplied. No files written."}
    out = inputs.out
    work = out.parent / f".{out.name}.importing"
    shutil.rmtree(work, ignore_errors=True)  # left by a run that was killed
    work.mkdir(parents=True)
    stage = ["reading the Altium files"]
    try:
        report = _relocate(_build(install, inputs, work, stage), str(work), str(out))
        (work / "import_report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        stage[0] = f"moving the project into {out}"
        _publish(work, out)
    except Exception as exc:
        shutil.rmtree(work, ignore_errors=True)
        detail = exc.message if isinstance(exc, KicadMcpError) else f"{type(exc).__name__}: {exc}"
        state = "was left as it was" if out.exists() else "was not created"
        raise ImportFailedError(
            f"Import stopped while {stage[0]}: {detail}. {out} {state}.",
            remedy=(exc.remedy if isinstance(exc, KicadMcpError) and exc.remedy
                    else "Fix the cause and run the import again; nothing needs cleaning up."),
        ) from exc

    summary = dict(report)
    for key in ("source_disagreements", "issues", "net_renames", "approximations", "not_converted",
                "inferred", "files"):
        summary[key] = _cap(report[key])
    if report["net_check"]:
        summary["net_check"] = dict(report["net_check"],
                                    topology_differences=_cap(report["net_check"]["topology_differences"]))
    if report["parity"]:
        summary["parity"] = dict(report["parity"], unexplained=_cap(report["parity"]["unexplained"]))
    summary["report_file"] = str(out / "import_report.json")
    return summary


def _relocate(obj, old: str, new: str):
    """The report with staging-folder paths turned into output-folder paths."""
    if isinstance(obj, str):
        return new + obj[len(old):] if obj.startswith(old) else obj
    if isinstance(obj, list):
        return [_relocate(x, old, new) for x in obj]
    if isinstance(obj, dict):
        return {k: _relocate(v, old, new) for k, v in obj.items()}
    return obj


def _previous_files(out: Path) -> set[str]:
    """Names of the files an earlier import wrote into `out`, from its report."""
    try:
        old = json.loads((out / "import_report.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    names = set()
    for entry in old.get("files", []):
        if not isinstance(entry, str):
            continue
        path = Path(entry)
        if path.parent.name == "token" and re.fullmatch(r"Altium_body_[0-9]+[.]wrl", path.name):
            names.add("token/" + path.name)
        elif path.name not in ("", ".", ".."):
            names.add(path.name)
    if isinstance(old.get("project"), str):
        names.add(Path(old["project"]).name)
    return names | set(_ALWAYS_WRITTEN)


def _publish(work: Path, out: Path) -> None:
    """Put the staged project in place, replacing only what an earlier import wrote."""
    if not out.exists():
        out.parent.mkdir(parents=True, exist_ok=True)
        os.replace(work, out)
        return
    # Merge just the generated models, preserving user files in token.
    previous = _previous_files(out)
    staged = {p.relative_to(work).as_posix(): p for p in work.rglob("*") if p.is_file()}
    token = out / "token"
    if any(n.startswith("token/") for n in previous | staged.keys()):
        if token.resolve() != out.resolve() / "token":
            raise ValueError("Refusing to write through redirected token directory")
        if (work / "token").is_dir():
            token.mkdir(exist_ok=True)
    for name in previous - staged.keys():
        (out / name).unlink(missing_ok=True)
    for name, path in staged.items():
        os.replace(path, out / name)
    if (work / "token").is_dir():
        (work / "token").rmdir()
    work.rmdir()


def _build(install, inputs: Inputs, out: Path, stage: list[str]) -> dict:
    """Everything the import writes, into `out` (the staging folder); returns the report."""
    sch_files, board_file, prj = inputs.sch_files, inputs.board_file, inputs.prj
    sheet_list, name = inputs.sheet_list, inputs.name

    board_parts = pcbdoc.read_board_parts(board_file) if board_file else None
    design = dz.build_design(sheet_list, name, board_parts, prj)

    pcb_path = out / f"{name}.kicad_pcb"
    board_text, board_refs, board_issues, joins, import_report = "", {}, [], [], None
    off_board: list[str] = []
    if board_file:
        stage[0] = "converting the board with kicad-cli"
        import_report = bd.import_board(install, board_file, pcb_path)
        stage[0] = "linking footprints to the schematic"
        raw = bd.normalize_round_holes(pcb_path.read_text(encoding="utf-8"))
        joins = bd.join_footprints(raw, board_parts)
        board_text, board_refs, board_issues = bd.rewrite_board(raw, joins, design)
        placed = [(fp, part) for fp, part in joins if part is not None]
        if placed:
            origin = (statistics.median(fp.x - part.x_mm for fp, part in placed),
                      statistics.median(fp.y + part.y_mm for fp, part in placed))
            edge = outline.read(board_file, origin)
            board_text, moved = outline.clean(board_text, edge)
            if moved:
                design.inferred.append({"what": "drawing beyond the board outline moved from Edge.Cuts to Dwgs.User",
                                        "count": moved})
            board_text, redrawn = milling.cut(board_text, edge, [(fp.x, fp.y) for fp, _ in joins])
            if redrawn:
                design.inferred.append({"what": "milling and crossing cutouts drawn again as contours on Edge.Cuts",
                                        "count": redrawn})
            numbers = bd.pad_numbers(board_text)        # a title drawing has no pads
            off_board = outline.off_board([(fp.ref, fp.x, fp.y) for fp, _ in joins if numbers.get(fp.ref)], edge)

    refs = dz.instance_references(design, board_refs)
    dz.unify_net_case(design, set(bd.board_pad_nets(board_text)))
    dz.separate_port_labels(design, set(bd.board_pad_nets(board_text)))
    if board_file:
        # A hidden supply pin that names no net: the board's pad says it joins the net of
        # its name. A passive one also needs a supply of that name in the schematic.
        pads = bd.board_pad_nets(board_text)
        supplies = {r.text("TEXT") for node in design.nodes()
                    for r in node.sheet.power_ports + node.sheet.net_labels}
        supplies |= {pin.name for node in design.nodes() for part in node.sheet.parts for pin in part.pins
                     if pin.hidden and pin.electrical == 7}
        for node in design.nodes():
            for part in node.sheet.parts:
                ref = refs.get((node.kicad_path, part.uid), part.designator)
                for pin in part.pins:
                    if (pin.hidden and (pin.electrical == 7 or pin.electrical == 4 and pin.name in supplies)
                            and not pin.rec.text("HIDDENNETNAME")
                            and (ref, pin.number) in pads.get(pin.name, ())):
                        kind = "passive supply" if pin.electrical == 4 else "supply"
                        pin.electrical = 7
                        pin.rec["HIDDENNETNAME"] = pin.name
                        design.inferred.append({"what": f"hidden {kind} from matching board pad",
                                                "ref": ref, "pin": pin.number, "net": pin.name})
    symbols.separate_hidden_pins([n.sheet for n in design.nodes()])
    if board_file:
        fields: dict[str, dict[str, str]] = {}
        for node in design.nodes():
            for part in node.sheet.parts:
                ref = refs.get((node.kicad_path, part.uid), part.designator)
                fields.setdefault(ref, {}).update(
                    {name: text for name, (text, _) in symbols.parameter_fields(part).items()})
        board_text = bd.add_fields(board_text, fields)
    footprints_by_ref = {fp.ref: fp for fp, _ in joins}
    disagreements = _disagreements(design, refs, board_issues, footprints_by_ref, joins, bool(board_file))

    version = cli.schematic_format_version(install)
    board_values = {fp.ref: fp.value for fp in bd.footprints(board_text) if fp.ref and fp.value}
    # Where neither side has a value (an unresolved Altium comment), both show
    # the library reference, as KiCad's first update would make them.
    lone_values = {}
    for node in design.nodes():
        for part in node.sheet.parts:
            ref = refs.get((node.kicad_path, part.uid), part.designator)
            if ref and not part.value and ref not in board_values:
                lone_values.setdefault(ref, part.libref)
    board_text = bd.fill_values(board_text, lone_values)
    # Altium's project variants: on each symbol instance, each footprint and the project.
    prj_variants = variants.read_variants(prj)
    instance_changes, footprint_changes, variant_report = variants.plan(design, refs, prj_variants)
    variant_names = [(v.name, v.description) for v in prj_variants]
    board_text = bd.add_variants(board_text, variant_names, footprint_changes)
    stage[0] = "writing the schematic"
    written = sheets.write_sheets(design, out, refs, bd.footprint_fields(board_text), version,
                                  board_values, instance_changes)
    root_sch = out / f"{name}.kicad_sch"
    _project_file(out / f"{name}.kicad_pro", design, variant_names)

    known = {d["ref"] for d in disagreements if d.get("ref")}
    # A part with a new UniqueId is still the same part when its designator is the only one of its name.
    exclude = _unpaired(disagreements, set(footprints_by_ref))
    pad_refs: set[str] = set()
    net_check, renames, parity = None, {}, None
    if board_file and sheet_list:
        stage[0] = "comparing the schematic's nets with the board's"
        sch_nets = verify.schematic_pin_nets(install, root_sch)
        drawn = {refs.get((node.kicad_path, part.uid), part.designator)
                 for node in design.nodes() for part in node.sheet.parts}
        unlike = [d for d in verify.pad_pin_differences(bd.pad_numbers(board_text), sch_nets, drawn)
                  if d["ref"] not in exclude]
        disagreements += unlike
        pad_refs = {d["ref"] for d in unlike}
        net_check = verify.compare_nets(
            bd.board_pad_nets(board_text), sch_nets, exclude,
            exclude_pins={(d["ref"], n) for d in unlike for n in d.get("pads", []) + d.get("pins", [])})
        renames = {b: s for b, s in net_check.pop("matched").items() if b != s}
        board_text = bd.rename_nets(board_text, renames)
        board_text = bd.assign_pad_nets(board_text, verify.lone_pins(sch_nets, exclude))
    geometry_report = {}
    if board_file:
        board_text, geometry_report = geometry.recover(board_file, board_text, joins, out, name)
        pcb_path.write_text(board_text, encoding="utf-8")
        stage[0] = "running KiCad's schematic parity check"
        padless = {ref for ref, numbers in bd.pad_numbers(board_text).items() if not numbers}
        parity = verify.parity(install, pcb_path, known, output=out / "parity.json", pad_refs=pad_refs,
                               padless=padless)

    issues = design.issues + written["issues"]
    erc = None
    if sheet_list:
        # ERC only informs the report; a failure to run it must not cost the project.
        stage[0] = "running ERC"
        try:
            erc = cli.erc_violation_count(install, root_sch)
        except Exception as exc:  # noqa: BLE001
            issues.append({"kind": "erc_failed",
                           "message": exc.message if isinstance(exc, KicadMcpError) else str(exc),
                           "note": "the project is complete; run run_erc on it to retry"})
    if board_file and sheet_list:
        aligned = _aligned(net_check, parity, issues, len(joins))
    else:
        aligned = None  # nothing to align with only one side
    report = {
        "output_dir": str(out),
        "project": str(out / f"{name}.kicad_pro"),
        "aligned": aligned,
        "production_panels": inputs.production_panels,
        "geometry_3d": geometry_report,
        "sources": {"schematics": [str(f) for f in sch_files],
                    "board": str(board_file) if board_file else None,
                    "project": str(prj) if prj else None},
        "net_scope": design.mode,
        "counts": {"sheets": len({id(n.sheet) for n in design.nodes()}),
                   "sheet_instances": len(design.nodes()),
                   "symbols": sum(len(n.sheet.parts) for n in design.nodes()),
                   "footprints": len(joins)},
        "source_disagreements": disagreements,
        "parts_off_board": off_board,
        "issues": issues,
        "net_check": net_check,
        "net_renames": [{"board": b, "schematic": s} for b, s in sorted(renames.items())],
        "parity": parity,
        "erc_violations": erc,
        "approximations": written["approximations"],
        "not_converted": written["not_converted"],
        "inferred": design.inferred,
        "variants": variant_report,
        "unreferenced_sheets": design.unreferenced,
        "board_import": import_report and {k: import_report.get(k) for k in ("statistics", "errors", "warnings")},
        # Every file in the folder, the report included, so a later overwrite
        # knows exactly what this import wrote.
        "files": sorted({str(p) for p in out.rglob("*") if p.is_file()}
                        | {str(out / "import_report.json")}),
    }
    return report
