"""Manufacturing outputs: every kicad-cli board export, and a fab-ready package.

`export_pcb` is one door to all of kicad-cli's board exporters (Gerber, drill,
position, IPC-2581, ODB++, STEP and the other 3D formats, SVG/PDF/DXF plots,
GenCAD, IPC-D-356, statistics). Its `options` are checked against the
exporter's own --help, so a flag this KiCad does not have is refused by name
rather than passed on to fail obscurely.

`manufacturing_package` is what a board house asks for, made in one call and
gated by DRC: Gerbers and drill files zipped together, the pick-and-place
(CPL) and BOM in the fab's own column layout, optional STEP / IPC-2581 /
ODB++ / assembly PDF, and a manifest with the facts the order form asks
(size, layers, thickness, smallest track, gap and hole).
"""

from __future__ import annotations

import csv
import fnmatch
import json
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
import zipfile
from functools import lru_cache
from pathlib import Path

from . import access
from . import cli as kcli
from . import hierarchy
from .errors import ToolInputError

#: exporter -> (output kind, default suffix). "dir" exporters take a folder.
PCB_EXPORTS: dict[str, tuple[str, str]] = {
    "gerbers": ("dir", ""),
    "drill": ("dir", ""),
    "pos": ("file", ".pos.csv"),
    "ipc2581": ("file", ".ipc2581.xml"),
    "odb": ("file", ".odb.zip"),
    "step": ("file", ".step"),
    "stpz": ("file", ".stpz"),
    "glb": ("file", ".glb"),
    "stl": ("file", ".stl"),
    "vrml": ("file", ".wrl"),
    "brep": ("file", ".brep"),
    "ply": ("file", ".ply"),
    "xao": ("file", ".xao"),
    "u3d": ("file", ".u3d"),
    "3dpdf": ("file", ".3d.pdf"),
    "svg": ("dir", ""),
    "pdf": ("dir", ""),
    "dxf": ("dir", ""),
    "ps": ("dir", ""),
    "gencad": ("file", ".cad"),
    "ipcd356": ("file", ".d356"),
    "stats": ("file", ".stats.json"),
}

#: Plot exporters that need a layer list.
LAYERED = ("gerbers", "svg", "pdf", "dxf", "ps")
#: Plot exporters that write one file or a folder of files, by `output`.
PLOTS = ("svg", "pdf", "dxf", "ps")

#: Board houses whose BOM/CPL layout and capabilities this module knows.
FABS = ("generic", "jlcpcb", "pcbway")

#: Field names that carry a fab's part number, most specific first.
PART_FIELDS = {
    "jlcpcb": ("LCSC", "LCSC Part", "LCSC Part #", "LCSC#", "JLCPCB", "JLCPCB Part", "JLC", "JLCPCB Part #"),
    "pcbway": ("MPN", "Manufacturer Part Number", "Manufacturer_Part_Number", "Mfr. Part #", "MFR PN"),
    "generic": ("MPN", "Manufacturer Part Number", "LCSC"),
}
MANUFACTURER_FIELDS = ("Manufacturer", "MFR", "Mfr", "Manufacturer_Name")
ROTATION_FIELDS = ("JLCPCB Rotation Offset", "JLC Rotation Offset", "Rotation Offset", "CPL Rotation")
POSITION_FIELDS = ("JLCPCB Position Offset", "JLC Position Offset", "Position Offset")


def _board(board: str | Path) -> Path:
    return kcli._require_file(board, ".kicad_pcb").resolve()


def _fab_dir(board: Path) -> Path:
    return board.parent / "fab"


@lru_cache(maxsize=64)
def _known_options(cli_path: str, fmt: str) -> frozenset[str]:
    """The long options `kicad-cli pcb export <fmt>` accepts, read from its --help."""
    from types import SimpleNamespace  # noqa: PLC0415
    result = kcli.run_cli(SimpleNamespace(cli_path=Path(cli_path)), ["pcb", "export", fmt, "--help"], timeout=60)
    return frozenset(re.findall(r"--([a-zA-Z0-9][a-zA-Z0-9-]*)", result["stdout"] + result["stderr"]))


def _option_args(install, fmt: str, options: dict | None) -> list[str]:
    """kicad-cli flags for `options`: True -> --flag, False/None -> left out, else --flag value."""
    if not options:
        return []
    known = _known_options(str(install.cli_path), fmt)
    args: list[str] = []
    for key, value in options.items():
        flag = str(key).lstrip("-").replace("_", "-")
        if flag in ("output", "o", "help", "layers", "variant"):
            raise ToolInputError(f"Pass {flag!r} as its own argument, not in options.",
                                 remedy="Use the tool's output / layers / variant parameters.")
        if known and flag not in known:
            close = sorted(k for k in known if flag.split("-")[0] in k)[:8]
            raise ToolInputError(
                f"kicad-cli pcb export {fmt} has no option --{flag}.",
                remedy="Options it has: " + ", ".join(sorted(known - {"help", "output"})[:60])
                       + (f". Close matches: {', '.join(close)}" if close else ""))
        if value is True:
            args.append(f"--{flag}")
        elif value is False or value is None:
            continue
        elif isinstance(value, (list, tuple)):
            for v in value:
                args += [f"--{flag}", str(v)]
        else:
            args += [f"--{flag}", str(value)]
    return args


def board_layers(board: Path) -> dict:
    """The board's enabled layers by role, read through pcbnew."""
    from . import pcb_file  # noqa: PLC0415 - pcbnew is optional for the rest
    pcbnew = pcb_file._pcbnew()
    with pcb_file._LOCK:
        pcb = pcb_file.load(board)
        enabled = [pcb.GetLayerName(i) for i in pcb.GetEnabledLayers().Seq()]
        std = {i: pcbnew.LayerName(i) for i in pcb.GetEnabledLayers().Seq()}
        copper = [pcb.GetLayerName(i) for i in pcb.GetEnabledLayers().CuStack()]
    canonical = list(std.values())
    return {"enabled": enabled, "canonical": canonical, "copper": [n for n in copper]}


def fab_layers(board: Path) -> list[str]:
    """The layers a board house needs: copper, mask, paste, silk and outline."""
    names = board_layers(board)["canonical"]
    want = [n for n in names if n.endswith(".Cu")]
    for extra in ("F.Paste", "B.Paste", "F.SilkS", "B.SilkS", "F.Silkscreen", "B.Silkscreen",
                  "F.Mask", "B.Mask", "Edge.Cuts"):
        if extra in names and extra not in want:
            want.append(extra)
    if "Edge.Cuts" not in want:
        want.append("Edge.Cuts")
    return want


def export_pcb(install, board: str | Path, fmt: str, output: str | Path | None = None,
               layers: list[str] | str | None = None, variant: str | None = None,
               options: dict | None = None, timeout: int = 600) -> dict:
    """Run one kicad-cli board exporter and report the files it wrote."""
    if fmt not in PCB_EXPORTS:
        raise ToolInputError(f"Unknown board export {fmt!r}.",
                             remedy="Use one of: " + ", ".join(PCB_EXPORTS))
    src = _board(board)
    kind, suffix = PCB_EXPORTS[fmt]
    options = dict(options or {})
    plot_modes = {"mode-single", "mode-multi", "mode-separate", "mode-multipage"}
    if fmt in PLOTS:
        # A plot to a file named .<fmt> is one file; anything else is a folder of
        # one file per layer (kicad-cli's own default is a single file, deprecated).
        single = bool(output) and Path(output).suffix.lower() == f".{fmt}"
        if single and not plot_modes & {k.replace("_", "-") for k in options}:
            options["mode-single"] = True
        if not single:
            kind = "dir"
            if not plot_modes & {k.replace("_", "-") for k in options}:
                options["mode-separate" if fmt == "pdf" else "mode-multi"] = True
        else:
            kind = "file"
    if output:
        out = Path(output)
    elif kind == "dir":
        out = _fab_dir(src) / fmt
    else:
        out = _fab_dir(src) / f"{src.stem}{suffix}"
    if kind == "dir":
        out.mkdir(parents=True, exist_ok=True)
    else:
        out.parent.mkdir(parents=True, exist_ok=True)

    args = ["pcb", "export", fmt, "-o", str(out) + ("/" if kind == "dir" else "")]
    if fmt in LAYERED:
        chosen = layers if layers else (fab_layers(src) if fmt == "gerbers" else None)
        if isinstance(chosen, str):
            chosen = [s.strip() for s in chosen.split(",") if s.strip()]
        if not chosen:
            raise ToolInputError(f"export {fmt} needs layers.",
                                 remedy='Pass layers, e.g. ["F.Cu", "F.SilkS", "Edge.Cuts"]; '
                                        "get_layers lists the board's.")
        args += ["--layers", ",".join(chosen)]
    elif layers:
        raise ToolInputError(f"export {fmt} takes no layer list.")
    if fmt == "stats":
        options = {"format": "json", **options}
    if fmt in ("step", "stpz", "glb", "stl", "vrml", "brep", "ply", "xao", "u3d"):
        options = {"force": True, **options}
    args += _option_args(install, fmt, options)
    args += kcli._variant_args(src, variant)
    args.append(str(src))

    before = _snapshot(out) if kind == "dir" else {}
    # a file already there may be an earlier export: only one this run wrote counts
    stamp_before = _stamp(out) if kind != "dir" else None
    result = kcli.run_cli(install, args, timeout=timeout)
    result["stdout"] = "\n".join(result["stdout"].splitlines()[-12:])
    if kind == "dir":
        files = sorted(str(p) for p, stamp in _snapshot(out).items() if before.get(p) != stamp)
        result["output_dir"] = str(out)
        result["files"] = files
        ok = bool(files)
    else:
        ok = out.is_file() and _stamp(out) != stamp_before
        result["output_file"] = str(out) if ok else None
        if ok:
            result["size_bytes"] = out.stat().st_size
    result["format"] = fmt
    result["ok"] = ok and result["returncode"] == 0
    if fmt == "stats" and ok:
        result["stats"] = clean_stats(json.loads(out.read_text(encoding="utf-8")))
    if not result["ok"] and not result["stderr"]:
        result["remedy"] = "kicad-cli wrote nothing; check the board opens in KiCad 10."
    return result


def _stamp(path: Path) -> tuple[int, int] | None:
    """When and how big `path` is, or None: tells a file this run wrote from one left by an earlier run."""
    try:
        st = path.stat()
    except OSError:
        return None
    return st.st_mtime_ns, st.st_size


def _snapshot(folder: Path) -> dict[Path, int]:
    if not folder.is_dir():
        return {}
    return {p: p.stat().st_mtime_ns for p in folder.rglob("*") if p.is_file()}


_MEASURE = re.compile(r"^\s*(-?\d+(?:[.,]\d+)?)\s*(mm²?)?\s*$")


def clean_stats(stats: dict) -> dict:
    """kicad-cli's statistics with numbers as numbers and 'none' for an empty measure.

    The decimal mark is that of KiCad's language: "30,0000 mm" in Italian.
    With no tracks KiCad reports the smallest track as 2147.48 mm (INT_MAX nm).
    """
    def conv(v):
        if isinstance(v, dict):
            return {k: conv(x) for k, x in v.items()}
        if isinstance(v, list):
            return [conv(x) for x in v]
        if isinstance(v, str):
            m = _MEASURE.match(v)
            if m:
                n = float(m.group(1).replace(",", "."))
                return None if m.group(2) and n > 2000 else n
        return v
    return conv(stats)


# --- design data for BOM and CPL --------------------------------------------


def root_schematic(board: Path) -> Path | None:
    """The project's root schematic: same name as the board, else the .kicad_pro's."""
    same = board.with_suffix(".kicad_sch")
    if same.is_file():
        return same
    folder = hierarchy.find_project_dir(board) or board.parent
    for pro in sorted(folder.glob("*.kicad_pro")):
        sch = pro.with_suffix(".kicad_sch")
        if sch.is_file():
            return sch
    return None


def design_parts(install, schematic: Path, variant: str | None = None) -> list[dict]:
    """Every component of the design with its fields and fitting flags, from kicad-cli's netlist."""
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
        net = Path(tmp) / "design.xml"
        result = kcli.export_netlist(install, schematic, net, "kicadxml", variant=variant)
        if not net.is_file():
            raise ToolInputError(f"kicad-cli could not read {schematic.name}: {result['stderr'][:400]}",
                                 remedy="Open the schematic in KiCad 10 and check it loads.")
        root = ET.parse(net).getroot()
    parts = []
    for comp in root.findall("./components/comp"):
        fields = {f.get("name", ""): (f.text or "").strip() for f in comp.findall("./fields/field")}
        props = {p.get("name", ""): p.get("value", "") for p in comp.findall("./property")}
        lib = comp.find("./libsource")
        parts.append({
            "reference": comp.get("ref", ""),
            "value": (comp.findtext("value") or "").strip(),
            "footprint": (comp.findtext("footprint") or "").strip(),
            "datasheet": (comp.findtext("datasheet") or "").strip(),
            "description": lib.get("description", "") if lib is not None else "",
            "lib_id": f"{lib.get('lib', '')}:{lib.get('part', '')}" if lib is not None else "",
            "fields": fields,
            "dnp": "dnp" in props,
            "in_bom": "exclude_from_bom" not in props,
            "on_board": "exclude_from_board" not in props,
        })
    return parts


def field(part: dict, names: tuple[str, ...]) -> str:
    """The first non-empty field among `names`, matched without regard to case."""
    lowered = {k.lower(): v for k, v in part["fields"].items()}
    for name in names:
        v = lowered.get(name.lower(), "")
        if v and v.strip() not in ("~", "-"):
            return v.strip()
    return ""


_REF = re.compile(r"^(.*?)(\d+)$")


def _ref_key(ref: str):
    m = _REF.match(ref)
    return (m.group(1), int(m.group(2))) if m else (ref, 0)


def bom_lines(parts: list[dict], fab: str = "generic") -> tuple[list[dict], list[dict]]:
    """Group fitted, BOM-listed parts into BOM lines; the second list is what was left out and why."""
    groups: dict[tuple, dict] = {}
    left_out = []
    for p in parts:
        if p["dnp"] or not p["in_bom"]:
            left_out.append({"reference": p["reference"], "why": "dnp" if p["dnp"] else "excluded_from_bom"})
            continue
        if p["reference"].startswith("#"):
            continue
        pn = field(p, PART_FIELDS.get(fab, PART_FIELDS["generic"]))
        mpn = field(p, PART_FIELDS["generic"][:2])
        key = (p["value"], p["footprint"], pn, mpn)
        line = groups.setdefault(key, {
            "value": p["value"], "footprint": p["footprint"], "part_number": pn, "mpn": mpn,
            "manufacturer": field(p, MANUFACTURER_FIELDS), "description": p["description"],
            "references": []})
        line["references"].append(p["reference"])
    lines = sorted(groups.values(), key=lambda line: _ref_key(sorted(line["references"], key=_ref_key)[0]))
    for line in lines:
        line["references"].sort(key=_ref_key)
        line["quantity"] = len(line["references"])
    return lines, left_out


def mount_types(board: Path) -> dict[str, str]:
    """reference -> "THT" or "SMD", from the footprints' pads on the board."""
    from . import pcb_file  # noqa: PLC0415
    pcbnew = pcb_file._pcbnew()
    out = {}
    with pcb_file._LOCK:
        for fp in pcb_file.load(board).GetFootprints():
            attrs = {pad.GetAttribute() for pad in fp.Pads()}
            out[str(fp.GetReference())] = "THT" if pcbnew.PAD_ATTRIB_PTH in attrs else "SMD"
    return out


def write_bom(lines: list[dict], out: Path, fab: str, mounts: dict[str, str] | None = None) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if fab == "jlcpcb":
            w.writerow(["Comment", "Designator", "Footprint", "LCSC Part #"])
            for line in lines:
                w.writerow([line["value"], ",".join(line["references"]),
                            line["footprint"].split(":")[-1], line["part_number"]])
        elif fab == "pcbway":
            w.writerow(["Item #", "Designator", "Qty", "Manufacturer", "Mfg Part #",
                        "Description / Value", "Package/Footprint", "Type"])
            for i, line in enumerate(lines, 1):
                kind = (mounts or {}).get(line["references"][0], "SMD")
                described = line["value"] + (f" ({line['description']})" if line["description"] else "")
                w.writerow([i, ",".join(line["references"]), line["quantity"], line["manufacturer"],
                            line["part_number"] or line["mpn"], described,
                            line["footprint"].split(":")[-1], kind])
        else:
            w.writerow(["Line", "Quantity", "References", "Value", "Footprint", "Manufacturer",
                        "MPN", "Description"])
            for i, line in enumerate(lines, 1):
                w.writerow([i, line["quantity"], ",".join(line["references"]), line["value"],
                            line["footprint"], line["manufacturer"], line["mpn"] or line["part_number"],
                            line["description"]])
    return out


def _parse_offset(text: str) -> tuple[float, float] | None:
    nums = re.findall(r"-?\d+(?:\.\d+)?", text or "")
    if len(nums) >= 2:
        return float(nums[0]), float(nums[1])
    return None


def cpl_rows(install, board: Path, parts: dict[str, dict], fab: str,
             rotation_offsets: dict[str, float] | None = None,
             variant: str | None = None) -> tuple[list[dict], list[str]]:
    """Placement rows from kicad-cli's position file, with per-part corrections.

    A part's rotation correction comes from its field (JLCPCB Rotation Offset,
    as the JLCPCB plugin reads it), else from `rotation_offsets`, which maps
    footprint-name globs to degrees ("SOT-23*": 180). Parts the schematic
    leaves out (DNP, not in BOM) are not placed.
    """
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
        pos = Path(tmp) / "pos.csv"
        result = export_pcb(install, board, "pos", pos, variant=variant,
                            options={"format": "csv", "units": "mm", "side": "both", "exclude-dnp": True})
        if not result["ok"]:
            raise ToolInputError(f"kicad-cli could not write the position file: {result['stderr'][:400]}")
        rows = list(csv.DictReader(pos.open(encoding="utf-8")))
    out, notes = [], []
    for r in rows:
        ref = r["Ref"]
        part = parts.get(ref)
        if part is not None and (part["dnp"] or not part["in_bom"]):
            continue
        x, y, rot = float(r["PosX"]), float(r["PosY"]), float(r["Rot"])
        side = "Top" if r["Side"].lower() == "top" else "Bottom"
        fp_name = r["Package"]
        offset = 0.0
        if part is not None and field(part, ROTATION_FIELDS):
            try:
                offset = float(field(part, ROTATION_FIELDS))
            except ValueError:
                notes.append(f"{ref}: rotation offset {field(part, ROTATION_FIELDS)!r} is not a number")
        elif rotation_offsets:
            for pattern, deg in rotation_offsets.items():
                if fnmatch.fnmatch(fp_name, pattern) or fnmatch.fnmatch(part["footprint"] if part else "", pattern):
                    offset = float(deg)
                    break
        if part is not None:
            shift = _parse_offset(field(part, POSITION_FIELDS))
            if shift:
                x, y = x + shift[0], y + shift[1]
        if offset:
            notes.append(f"{ref}: rotated {offset:+g} deg for the assembler")
        rot = (rot + offset) % 360
        out.append({"Designator": ref, "Val": r["Val"], "Package": fp_name,
                    "Mid X": round(x, 4), "Mid Y": round(y, 4), "Rotation": round(rot, 3), "Layer": side})
    out.sort(key=lambda row: _ref_key(row["Designator"]))
    return out, notes


def write_cpl(rows: list[dict], out: Path, fab: str) -> Path:
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        if fab == "jlcpcb":
            w.writerow(["Designator", "Mid X", "Mid Y", "Layer", "Rotation"])
            for r in rows:
                w.writerow([r["Designator"], f"{r['Mid X']}mm", f"{r['Mid Y']}mm", r["Layer"], r["Rotation"]])
        else:
            w.writerow(["Designator", "Value", "Package", "Mid X (mm)", "Mid Y (mm)", "Rotation", "Layer"])
            for r in rows:
                w.writerow([r["Designator"], r["Val"], r["Package"], r["Mid X"], r["Mid Y"],
                            r["Rotation"], r["Layer"]])
    return out


# --- the package ------------------------------------------------------------
#
# The default layout is a complete production set (PCB, panel and assembly
# from one zip):
#
#   <board>.pdf, <board>_bom.csv               schematic PDF and BOM, beside the board
#   fabrication/gerber/                        Gerbers, PTH/NPTH Excellon (mm), drill maps
#                                              (PDF), drill report, job file
#   fabrication/assembly/<board>_bom.csv       BOM (Riferimenti, Valore, Footprint, Qtà, ...)
#   fabrication/assembly/<board>_coordinate.csv  pick and place, mm, both sides
#   fabrication/assembly/<board>_piazzamento.pdf  placement drawing, top and bottom
#   fabrication/assembly/<board>_top_bottom_2D_3D.pdf  2D copper/silk and 3D views
#   fabrication/panel/gerber/                  the KiKit panel's Gerbers and drill, with
#                                              User.Comments (V-score lines)
#   fabrication/fixture/                       when the board has test points: point list, net
#                                              coverage, drawings, IPC-D-356 netlist
#   panel/<board>_panel.kicad_pcb              the panel board (a project file, not a deliverable)
#   <board>_rev<N>_fabrication.zip             the whole fabrication/ tree
#
# Schematics never go into fabrication/: they are delivered apart.

BOM_COLUMNS = {
    "it": (["Reference", "Value", "Footprint", "${QUANTITY}", "Description", "MPN", "Note", "${DNP}"],
           ["Riferimenti", "Valore", "Footprint", "Qtà", "Descrizione", "MPN", "Note", "DNP"]),
    "en": (["Reference", "Value", "Footprint", "${QUANTITY}", "Description", "MPN", "Note", "${DNP}"],
           ["References", "Value", "Footprint", "Qty", "Description", "MPN", "Note", "DNP"]),
}
POSITION_NAME = {"it": "coordinate", "en": "positions"}
PANEL_PRESET = "kikit_panel.json"


def board_revision(board: Path, schematic: Path | None) -> str:
    """The revision in the board's title block, else "1" (the first fabrication run).

    The schematic's revision is the design's version (e.g. 3.0), not
    the board's fabrication revision, so it is not used."""
    for path in (board,):
        if path is None or not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        m = re.search(r'\(title_block.*?\(rev\s+"([^"]*)"', text[:200000], re.S)
        if m and m.group(1).strip():
            return re.sub(r"^(rev\.?\s*)", "", m.group(1).strip(), flags=re.I)
    return "1"


def find_kikit() -> str | None:
    import os  # noqa: PLC0415
    env = os.environ.get("KICAD_MCP_KIKIT")
    if env and Path(env).exists():
        return env
    return shutil.which("kikit")


def _clear(folder: Path) -> None:
    if folder.exists():
        shutil.rmtree(folder)
    folder.mkdir(parents=True)


def gerbers_and_drill(install, board: Path, folder: Path, variant: str | None = None,
                      extra_layers: tuple[str, ...] = ()) -> dict:
    """Gerbers and Excellon for production: soldermask subtracted from silk,
    zones refilled, PTH and NPTH apart in mm, PDF drill maps and a drill report."""
    layers = fab_layers(board)
    names = board_layers(board)["canonical"]
    layers += [n for n in extra_layers if n in names and n not in layers]
    g = export_pcb(install, board, "gerbers", folder, layers=layers, variant=variant,
                   options={"subtract-soldermask": True, "check-zones": True})
    if not g["ok"]:
        raise ToolInputError("Gerber export failed: " + (g["stderr"] or g["stdout"])[:600])
    d = export_pcb(install, board, "drill", folder,
                   options={"format": "excellon", "excellon-units": "mm", "excellon-separate-th": True,
                            "generate-map": True, "map-format": "pdf", "generate-report": True,
                            "report-path": str(folder / f"{board.stem}-drill-report.txt")})
    if not d["ok"]:
        raise ToolInputError("Drill export failed: " + (d["stderr"] or d["stdout"])[:600])
    return {"layers": layers, "files": sorted(p.name for p in folder.iterdir() if p.is_file())}


def panelize(board: Path, preset: Path | dict, out: Path, timeout: int = 900) -> dict:
    """Run KiKit on `board` with a preset; returns the panel board path."""
    import subprocess  # noqa: PLC0415
    kikit = find_kikit()
    if kikit is None:
        raise ToolInputError("KiKit is not installed, so no panel can be made.",
                             remedy="Install KiKit (pip install kikit, or your distribution's package), "
                                    "or set KICAD_MCP_KIKIT to the kikit executable; pass panel=False to skip.")
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_preset = None
    if isinstance(preset, dict):
        tmp_preset = out.parent / f"{out.stem}.preset.json"
        tmp_preset.write_text(json.dumps(preset, indent=2), encoding="utf-8")
        preset = tmp_preset
    proc = subprocess.run([kikit, "panelize", "-p", str(preset), str(board), str(out)],
                          capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if tmp_preset is not None:
        tmp_preset.unlink(missing_ok=True)
    if proc.returncode != 0 or not out.is_file():
        raise ToolInputError("KiKit could not make the panel: " + (proc.stderr or proc.stdout)[-800:],
                             remedy="Check the preset (kikit panelize -p PRESET BOARD OUT), or pass panel=False.")
    return {"panel_board": str(out), "preset": str(preset) if tmp_preset is None else "inline"}


def _scratch(name: str) -> Path:
    """A fresh temp file path of its own: two runs on same-named boards must not share one."""
    return Path(tempfile.mkdtemp(prefix="kicad-mcp-")) / name


def accepted_file(board: Path) -> Path:
    return board.with_name(f"{board.stem}.kicad_mcp.json")


def load_accepted(board: Path) -> list[dict]:
    try:
        data = json.loads(accepted_file(board).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [a for a in data.get("accepted_drc", []) if isinstance(a, dict)]


def _violation_key(v: dict) -> tuple[str, frozenset]:
    return v.get("type", ""), frozenset(i.get("uuid", "") for i in v.get("items", []))


def accept_violations(install, board: str | Path, violation_type: str | None = None,
                      item: str | None = None, note: str = "", remove: bool = False) -> dict:
    """Record DRC violations as accepted (or take them back) in <board>.kicad_mcp.json."""
    import datetime  # noqa: PLC0415
    src = _board(board)
    store = accepted_file(src)
    accepted = load_accepted(src)
    if remove:
        keep = [a for a in accepted
                if not ((not violation_type or fnmatch.fnmatch(a["type"], violation_type))
                        and (not item or any(fnmatch.fnmatch(d, item) for d in a.get("descriptions", []))))]
        removed = len(accepted) - len(keep)
        store.write_text(json.dumps({"accepted_drc": keep}, indent=2), encoding="utf-8")
        return {"board": str(src), "removed": removed, "accepted": keep, "file": str(store)}
    if not violation_type and not item:
        raise ToolInputError("Say which violations: violation_type and/or item.",
                             remedy='e.g. violation_type="items_not_allowed", item="Footprint J7".')
    tmp = _scratch(f"{src.stem}.accept.json")
    kcli.pcb_drc(install, src, output=tmp, limit=0)
    report = json.loads(tmp.read_text(encoding="utf-8"))
    have = {_violation_key(a) for a in (
        {"type": a["type"], "items": [{"uuid": u} for u in a["uuids"]]} for a in accepted)}
    added = []
    for v in report.get("violations", []):
        descriptions = [i.get("description", "") for i in v.get("items", [])]
        if violation_type and not fnmatch.fnmatch(v.get("type", ""), violation_type):
            continue
        if item and not any(fnmatch.fnmatch(d, item) for d in descriptions):
            continue
        if _violation_key(v) in have:
            continue
        have.add(_violation_key(v))
        entry = {"type": v.get("type", ""), "uuids": sorted(i.get("uuid", "") for i in v.get("items", [])),
                 "descriptions": descriptions, "description": v.get("description", ""),
                 "severity": v.get("severity", ""), "note": note,
                 "accepted_on": datetime.date.today().isoformat()}
        accepted.append(entry)
        added.append(entry)
    if not added:
        raise ToolInputError("No current DRC violation matches.",
                             remedy="run_drc lists the violations with their type and items.")
    store.write_text(json.dumps({"accepted_drc": accepted}, indent=2), encoding="utf-8")
    return {"board": str(src), "added": added, "accepted_total": len(accepted), "file": str(store)}


def drc_gate(install, board: Path, parity: bool = True) -> dict:
    """DRC (with schematic parity) as a go / no-go: errors, unrouted connections and
    parity errors block; violations accepted with accept_drc_violations do not."""
    tmp = _scratch(f"{board.stem}.drc.json")
    drc = kcli.pcb_drc(install, board, output=tmp, limit=0, schematic_parity=parity)
    try:
        report = json.loads(tmp.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise ToolInputError("DRC did not run: " + (drc.get("stderr") or "no report")[:400],
                             remedy="Check the board opens in KiCad 10, or pass check_drc=False.") from None
    accepted = {(a["type"], frozenset(a.get("uuids", []))) for a in load_accepted(board)}
    errors, accepted_hits = [], []
    for v in report.get("violations", []):
        if v.get("severity") != "error":
            continue
        (accepted_hits if _violation_key(v) in accepted else errors).append(v)
    parity_errors = [v for v in report.get("schematic_parity", []) if v.get("severity") == "error"]
    warnings = [v for v in report.get("violations", []) if v.get("severity") == "warning"]

    def brief(v):
        return {"type": v.get("type"), "description": v.get("description"),
                "items": [i.get("description") for i in v.get("items", [])]}

    # parity asked for but not run (a sheet kicad-cli cannot load): no parity errors
    # in the report means nothing was compared, not that board and schematic agree
    unavailable = drc.get("schematic_parity_unavailable")
    out = {
        "ok": not errors and not report.get("unconnected_items") and not parity_errors and not unavailable,
        "errors": [brief(v) for v in errors],
        "accepted": [brief(v) for v in accepted_hits],
        "unconnected": len(report.get("unconnected_items", [])),
        "parity_errors": [brief(v) for v in parity_errors],
        "warnings": len(warnings),
        "warnings_by_type": drc.get("counts_by_type", {}),
        "parity_warnings_by_type": drc.get("schematic_parity_by_type") or {},
        "report_file": str(tmp),
    }
    if unavailable:
        out["parity_unavailable"] = unavailable
    return out


def manufacturing_package(install, board: str | Path, output_dir: str | Path | None = None,
                          fab: str | None = None, variant: str | None = None,
                          check_drc: bool = True, allow_drc_errors: bool = False,
                          language: str = "it", assembly: bool = True, assembly_pdfs: bool = True,
                          panel: bool | str | dict | None = None, schematic_pdf: bool = True,
                          make_zip: bool = True, revision: str | None = None,
                          step: bool = False, ipc2581: bool = False, odb: bool = False, interactive_bom: bool = True,
                          rotation_offsets: dict[str, float] | None = None,
                          fixture: bool | dict | None = None) -> dict:
    """The production file set, gated by DRC; see the module notes."""
    from . import assembly_doc  # noqa: PLC0415
    if fab not in (None, *FABS):
        raise ToolInputError(f"Unknown fab {fab!r}.", remedy="Use one of: " + ", ".join(FABS))
    if language not in BOM_COLUMNS:
        raise ToolInputError(f"Unknown language {language!r}.", remedy="Use 'it' or 'en'.")
    src = _board(board)
    root = Path(output_dir) if output_dir else src.parent
    fab_dir = root / "fabrication"
    sch = root_schematic(src)
    rev = revision or board_revision(src, sch)
    out: dict = {"board": str(src), "fabrication": str(fab_dir), "revision": rev, "files": {},
                 "warnings": []}

    if check_drc:
        gate = drc_gate(install, src, parity=sch is not None)
        out["drc"] = gate
        if not gate["ok"] and not allow_drc_errors:
            out["blocked"] = True
            out["remedy"] = ("Fix the DRC errors, unrouted connections and schematic parity errors "
                             "(run_drc lists them), and any sheet in drc.parity_unavailable that "
                             "kicad-cli cannot load. A violation you have decided to live with: "
                             "accept_drc_violations. Or pass allow_drc_errors=True.")
            return out

    # gerber/
    gerber_dir = fab_dir / "gerber"
    _clear(gerber_dir)
    g = gerbers_and_drill(install, src, gerber_dir, variant)
    out["layers"] = g["layers"]
    out["files"]["gerber"] = [str(gerber_dir / n) for n in g["files"]]

    # assembly/
    asm = fab_dir / "assembly"
    if assembly:
        asm.mkdir(parents=True, exist_ok=True)
        stale = [asm / f"{src.stem}_bom.csv", asm / f"{src.stem}_{POSITION_NAME[language]}.csv"]
        for p in stale:
            p.unlink(missing_ok=True)
        pos = export_pcb(install, src, "pos", asm / f"{src.stem}_{POSITION_NAME[language]}.csv",
                         variant=variant, options={"side": "both", "format": "csv", "units": "mm"})
        if pos["ok"]:
            out["files"]["positions"] = pos["output_file"]
        else:
            out["warnings"].append("Position file failed: " + pos["stderr"][:300])
        if sch is None:
            out["warnings"].append("No schematic beside the board: no BOM.")
        else:
            fields, labels = BOM_COLUMNS[language]
            bom_args = dict(variant=variant, fields=fields, labels=labels,
                            group_by=["Value", "Footprint", "${DNP}"], sort_field="Reference",
                            ref_range_delimiter="")
            bom = kcli.export_bom(install, sch, asm / f"{src.stem}_bom.csv", **bom_args)
            if bom.get("output_file"):
                out["files"]["bom"] = bom["output_file"]
                beside = src.with_name(f"{src.stem}_bom.csv")
                shutil.copy(bom["output_file"], beside)
                out["files"]["bom_beside_board"] = str(beside)
            else:
                out["warnings"].append("BOM failed: " + bom.get("stderr", "")[:300])
        if fab in ("jlcpcb", "pcbway") and sch is not None:
            parts = design_parts(install, sch, variant)
            lines, _ = bom_lines(parts, fab)
            out["files"][f"bom_{fab}"] = str(write_bom(lines, asm / f"{src.stem}_bom_{fab}.csv", fab,
                                                       mount_types(src)))
            rows, notes = cpl_rows(install, src, {p["reference"]: p for p in parts}, fab,
                                   rotation_offsets, variant)
            out["files"][f"cpl_{fab}"] = str(write_cpl(rows, asm / f"{src.stem}_cpl_{fab}.csv", fab))
            missing = [",".join(line["references"]) for line in lines if not line["part_number"]]
            if missing:
                out["warnings"].append(f"{len(missing)} {fab} BOM line(s) without a part number: "
                                       + "; ".join(missing[:20]))
            if notes:
                out["cpl_notes"] = notes
        if assembly_pdfs:
            try:
                out["files"].update(assembly_doc.make(install, src, asm, language=language, variant=variant))
            except ToolInputError as exc:
                out["warnings"].append(f"Assembly PDFs not made: {exc.message} {exc.remedy}".strip())
        if interactive_bom:
            from . import ibom  # noqa: PLC0415
            try:
                made = ibom.interactive_bom(install, src, asm / f"{src.stem}_ibom.html", variant=variant)
                out["files"]["interactive_bom"] = made["output_file"]
            except Exception as exc:  # noqa: BLE001 - an extra, never worth failing the package
                out["warnings"].append(f"Interactive BOM not made: {exc}")

    # fixture/
    fixture_dir = fab_dir / "fixture"
    if fixture_dir.exists():
        shutil.rmtree(fixture_dir)
    if fixture is not False:
        from . import fixture_maps  # noqa: PLC0415
        try:
            made = fixture_maps.make(install, src, fixture_dir, language, fixture)
            if made is None and fixture is not None:
                raise ToolInputError("The board has no test points.",
                                     remedy="Place them with place_bottom_test_points first.")
        except ToolInputError as exc:
            if fixture is not None:
                raise
            out["warnings"].append(f"Fixture files not made: {exc.message}")
            made = None
        if made:
            files, out["fixture"] = made
            out["files"].update(files)
            bare = out["fixture"]["flying_probe"]["uncovered"]
            if bare:
                out["warnings"].append(f"{len(bare)} net(s) without a reachable test point: "
                                       + ", ".join(bare[:20]))
            if "netlist_error" in out["fixture"]:
                out["warnings"].append("IPC-D-356 netlist failed: " + out["fixture"]["netlist_error"])

    # panel/
    preset = None
    if panel is None or panel is True:
        found = src.with_name(PANEL_PRESET)
        if found.is_file():
            preset = found
        elif panel is True:
            raise ToolInputError(f"No {PANEL_PRESET} beside the board to panelise with.",
                                 remedy="Pass panel as a preset path or a KiKit preset dict.")
    elif isinstance(panel, (str, dict)):
        preset = Path(panel) if isinstance(panel, str) else panel
    if preset is not None:
        panel_board = root / "panel" / f"{src.stem}_panel.kicad_pcb"
        try:
            access.check_kikit()
            made = panelize(src, preset, panel_board)
            panel_gerber = fab_dir / "panel" / "gerber"
            _clear(panel_gerber)
            pg = gerbers_and_drill(install, panel_board, panel_gerber, None,
                                   extra_layers=("User.Comments", "Cmts.User"))
            out["panel"] = {**made, "layers": pg["layers"],
                            "v_score_layer": "User.Comments" if "User.Comments" in pg["layers"] else None}
            out["files"]["panel_gerber"] = [str(panel_gerber / n) for n in pg["files"]]
        except ToolInputError as exc:
            if panel is None:
                out["warnings"].append(f"Panel not made: {exc.message}")
            else:
                raise

    # mechanical extras
    for fmt, wanted, suffix, options in (("step", step, ".step", {"subst-models": True}),
                                         ("ipc2581", ipc2581, ".ipc2581.xml", None),
                                         ("odb", odb, ".odb.zip", None)):
        if wanted:
            r = export_pcb(install, src, fmt, fab_dir / "mechanical" / f"{src.stem}{suffix}",
                           variant=variant, options=options)
            if r["ok"]:
                out["files"][fmt] = r["output_file"]
            else:
                out["warnings"].append(f"{fmt} export failed: {(r['stderr'] or r['stdout'])[:300]}")

    # schematic PDF, beside the board (never in fabrication/)
    if schematic_pdf and sch is not None:
        plot = kcli.export_plot(install, sch, "pdf", sch.with_suffix(".pdf"), variant=variant)
        if plot.get("output_file"):
            out["files"]["schematic_pdf"] = plot["output_file"]

    if make_zip:
        archive = root / f"{src.stem}_rev{rev}_fabrication.zip"
        archive.unlink(missing_ok=True)
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as z:
            for p in sorted(fab_dir.rglob("*")):
                if p.is_file() and p.suffix.lower() != ".zip" and not p.name.endswith((".kicad_prl", ".lck")):
                    z.write(p, p.relative_to(root).as_posix())
        out["files"]["zip"] = str(archive)
        out["zip_entries"] = len(zipfile.ZipFile(archive).namelist())

    stats = export_pcb(install, src, "stats", _scratch(f"{src.stem}.stats.json"))
    if stats.get("stats"):
        b = stats["stats"].get("board", {})
        out["board_facts"] = {
            "width_mm": b.get("width"), "height_mm": b.get("height"),
            "thickness_mm": b.get("board_thickness"),
            "copper_layers": len([n for n in out["layers"] if n.endswith(".Cu")]),
            "min_track_width_mm": b.get("min_track_width"),
            "min_clearance_mm": b.get("min_track_clearance"),
            "min_drill_mm": b.get("min_drill_diameter"),
            "hole_count": sum(int(h.get("count") or 0) for h in stats["stats"].get("drill_holes", [])),
            "pads": stats["stats"].get("pads"), "vias": stats["stats"].get("vias"),
            "components": (stats["stats"].get("components") or {}).get("total"),
        }
    return out
