"""Engineering checks on a design: manufacturability against a fab's limits,
trace impedance from the real stackup, current capacity (IPC-2221), routed net
lengths with diff-pair skew and voltage drop, and SPICE simulation via ngspice.
"""

from __future__ import annotations

import itertools
import json
import math
import re
import shutil
import subprocess
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import access
from . import cli as kcli
from .errors import ToolInputError

# --- fab capabilities --------------------------------------------------------------
# Standard (no surcharge) limits, mm. Fabs change these: the source says where to check.

CAPABILITIES = {
    "jlcpcb": {
        "source": "https://jlcpcb.com/capabilities/pcb-capabilities",
        "max_layers": 32, "max_size": (400.0, 500.0), "min_size": (6.0, 6.0),
        2: {"track": 0.127, "clearance": 0.127, "via_drill": 0.3, "via_diameter": 0.5, "annular": 0.13,
            "pth_drill": 0.3, "npth_drill": 0.5, "copper_edge": 0.3, "hole_to_hole": 0.5, "hole_clearance": 0.2,
            "silk_text_height": 1.0, "silk_text_thickness": 0.15, "silk_clearance": 0.15},
        4: {"track": 0.09, "clearance": 0.09, "via_drill": 0.15, "via_diameter": 0.25, "annular": 0.05,
            "pth_drill": 0.15, "npth_drill": 0.5, "copper_edge": 0.3, "hole_to_hole": 0.5, "hole_clearance": 0.2,
            "silk_text_height": 1.0, "silk_text_thickness": 0.15, "silk_clearance": 0.15},
    },
    "pcbway": {
        "source": "https://www.pcbway.com/capabilities.html",
        "max_layers": 14, "max_size": (500.0, 1100.0), "min_size": (5.0, 5.0),
        2: {"track": 0.1, "clearance": 0.1, "via_drill": 0.2, "via_diameter": 0.45, "annular": 0.15,
            "pth_drill": 0.2, "npth_drill": 0.5, "copper_edge": 0.3, "hole_to_hole": 0.5, "hole_clearance": 0.2,
            "silk_text_height": 0.8, "silk_text_thickness": 0.15, "silk_clearance": 0.15},
        4: {"track": 0.1, "clearance": 0.1, "via_drill": 0.2, "via_diameter": 0.4, "annular": 0.1,
            "pth_drill": 0.2, "npth_drill": 0.5, "copper_edge": 0.3, "hole_to_hole": 0.5, "hole_clearance": 0.2,
            "silk_text_height": 0.8, "silk_text_thickness": 0.15, "silk_clearance": 0.15},
    },
}

# DRC violation types that are manufacturing limits (not design intent).
FAB_TYPES = {
    "clearance", "track_width", "annular_width", "drill_out_of_range", "via_diameter",
    "hole_clearance", "hole_to_hole", "copper_edge_clearance", "text_height", "text_thickness",
    "silk_over_copper", "silk_edge_clearance", "silk_overlap", "connection_width", "microvia_drill_out_of_range",
    "padstack", "isolated_copper", "starved_thermal",
}


def capability(fab: str, layers: int) -> dict:
    fab = fab.lower()
    if fab not in CAPABILITIES:
        raise ToolInputError(f"No capability table for {fab!r}.", remedy="Use " + ", ".join(CAPABILITIES) + ".")
    table = CAPABILITIES[fab]
    return dict(table[2 if layers <= 2 else 4])


def check_dfm(install, board: str | Path, fab: str = "jlcpcb", overrides: dict | None = None) -> dict:
    """Run kicad-cli's DRC on a copy whose board rules are the fab's limits.

    The copy carries the board and its project (net classes), with every net
    class clearance and the board minimums set to the fab's numbers, custom
    rules and exclusions left out: what remains is what the fab cannot make.
    """
    from . import pcb_file  # noqa: PLC0415
    board = pcb_file.require_board_file(board)
    pcbnew = pcb_file._pcbnew()
    with pcb_file._LOCK:
        pcb = pcb_file.load(board)
        layers = pcb.GetCopperLayerCount()
        box = pcb.GetBoardEdgesBoundingBox()
        size = (pcbnew.ToMM(box.GetWidth()), pcbnew.ToMM(box.GetHeight()))
        measured = _measure(pcbnew, pcb)
    limits = capability(fab, layers)
    limits.update(overrides or {})
    table = CAPABILITIES[fab.lower()]
    problems = []
    if layers > table["max_layers"]:
        problems.append({"check": "layers", "value": layers, "limit": table["max_layers"]})
    long_side, short_side = max(size), min(size)
    if long_side > max(table["max_size"]) or short_side > min(table["max_size"]):
        problems.append({"check": "board_size_max", "value": [round(s, 2) for s in size], "limit": table["max_size"]})
    if short_side < min(table["min_size"]):
        problems.append({"check": "board_size_min", "value": [round(s, 2) for s in size], "limit": table["min_size"],
                         "note": "Smaller boards are made in a panel (export_manufacturing panel=...)."})
    for key, lim, label in (("min_track_mm", "track", "track width"), ("min_via_drill_mm", "via_drill", "via drill"),
                            ("min_via_diameter_mm", "via_diameter", "via diameter"),
                            ("min_via_annular_mm", "annular", "via annular ring"),
                            ("min_pth_drill_mm", "pth_drill", "plated hole"),
                            ("min_npth_drill_mm", "npth_drill", "non-plated hole"),
                            ("min_pad_annular_mm", "annular", "pad annular ring")):
        v = measured.get(key)
        if v is not None and v < limits[lim] - 1e-6:
            problems.append({"check": label, "value": v, "limit": limits[lim]})

    with tempfile.TemporaryDirectory(prefix="kicad_mcp_dfm_") as folder:
        tmp = Path(folder)
        copy = tmp / board.name
        shutil.copy2(board, copy)
        pro = board.with_suffix(".kicad_pro")
        data = json.loads(pro.read_text(encoding="utf-8")) if pro.is_file() else {}
        rules = data.setdefault("board", {}).setdefault("design_settings", {}).setdefault("rules", {})
        rules.update({"min_clearance": limits["clearance"], "min_track_width": limits["track"],
                      "min_via_annular_width": limits["annular"], "min_via_diameter": limits["via_diameter"],
                      "min_through_hole_diameter": min(limits["pth_drill"], limits["via_drill"]),
                      "min_copper_edge_clearance": limits["copper_edge"], "min_hole_to_hole": limits["hole_to_hole"],
                      "min_hole_clearance": limits["hole_clearance"], "min_silk_clearance": limits["silk_clearance"],
                      "min_text_height": limits["silk_text_height"],
                      "min_text_thickness": limits["silk_text_thickness"]})
        for cls in (data.get("net_settings") or {}).get("classes") or []:
            cls["clearance"] = limits["clearance"]
        data["board"]["design_settings"]["drc_exclusions"] = []
        severities = data["board"]["design_settings"].setdefault("rule_severities", {})
        for t in ("silk_overlap", "silk_over_copper", "silk_edge_clearance", "text_height", "text_thickness"):
            severities[t] = "warning"
        copy.with_suffix(".kicad_pro").write_text(json.dumps(data, indent=2), encoding="utf-8")
        drc = kcli.pcb_drc(install, copy, output=tmp / "dfm.json")
        if not drc.get("report_file"):
            raise ToolInputError("Fabrication DRC did not produce a report.")
        report = json.loads(Path(drc["report_file"]).read_text(encoding="utf-8"))
    violations = []
    for v in report.get("violations", []):
        if v.get("type") not in FAB_TYPES:
            continue
        violations.append({"type": v["type"], "severity": v.get("severity"), "description": v.get("description"),
                           "items": [{"description": i.get("description"), "pos": i.get("pos")}
                                     for i in v.get("items", [])][:2]})
    by_type: dict[str, int] = {}
    for v in violations:
        by_type[v["type"]] = by_type.get(v["type"], 0) + 1
    errors = [v for v in violations if v["severity"] == "error"]
    return {"board": str(board), "fab": fab, "copper_layers": layers, "board_size_mm": [round(s, 2) for s in size],
            "limits_mm": limits, "source": table["source"], "measured": measured,
            "ok": not problems and not errors, "problems": problems,
            "drc_violations": len(violations), "drc_errors": len(errors), "by_type": by_type,
            "violations": violations[:100]}


def _measure(pcbnew, pcb) -> dict:
    mm = pcbnew.ToMM
    out: dict = {}

    def low(key, value):
        if value is not None and (out.get(key) is None or value < out[key]):
            out[key] = round(value, 4)
    for t in pcb.GetTracks():
        if isinstance(t, pcbnew.PCB_VIA):
            drill, dia = mm(t.GetDrillValue()), mm(t.GetWidth(pcbnew.F_Cu))
            low("min_via_drill_mm", drill)
            low("min_via_diameter_mm", dia)
            low("min_via_annular_mm", (dia - drill) / 2)
        else:
            low("min_track_mm", mm(t.GetWidth()))
    for fp in pcb.GetFootprints():
        for pad in fp.Pads():
            size = pad.GetDrillSize()
            if size.x <= 0:
                continue
            drill = mm(min(size.x, size.y))
            if pad.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH:
                low("min_npth_drill_mm", drill)
            else:
                low("min_pth_drill_mm", drill)
                psize = pad.GetSize(pcbnew.F_Cu) if _takes_layer(pad) else pad.GetSize()
                low("min_pad_annular_mm", (mm(min(psize.x, psize.y)) - drill) / 2)
    return out


def _takes_layer(pad) -> bool:
    try:
        pad.GetSize(0)
        return True
    except TypeError:
        return False


# --- impedance ---------------------------------------------------------------------

COPPER_MM_PER_OZ = 0.0348


def _wheeler_dw(w: float, h: float, t: float) -> float:
    if t <= 0:
        return 0.0
    if w / h < 1 / (2 * math.pi):
        return t / math.pi * (1 + math.log(4 * math.pi * w / t))
    return t / math.pi * (1 + math.log(2 * h / t))


def microstrip(w: float, h: float, er: float, t: float = 0.035) -> dict:
    """Hammerstad-Jensen with Wheeler's thickness correction."""
    u = (w + _wheeler_dw(w, h, t)) / h
    a = 1 + math.log((u ** 4 + (u / 52) ** 2) / (u ** 4 + 0.432)) / 49 + math.log(1 + (u / 18.1) ** 3) / 18.7
    b = 0.564 * ((er - 0.9) / (er + 3)) ** 0.053
    e_eff = (er + 1) / 2 + (er - 1) / 2 * (1 + 10 / u) ** (-a * b)
    f = 6 + (2 * math.pi - 6) * math.exp(-((30.666 / u) ** 0.7528))
    z0 = 60 * math.log(f / u + math.sqrt(1 + 4 / u ** 2)) / math.sqrt(e_eff)
    return {"z0": z0, "e_eff": e_eff, "delay_ps_per_mm": math.sqrt(e_eff) / 0.299792458}


def stripline(w: float, b: float, er: float, t: float = 0.035) -> dict:
    """Symmetric stripline, IPC-2141 (b = plane-to-plane spacing)."""
    z0 = 60 / math.sqrt(er) * math.log(4 * b / (0.67 * math.pi * (0.8 * w + t)))
    return {"z0": z0, "e_eff": er, "delay_ps_per_mm": math.sqrt(er) / 0.299792458}


def impedance(kind: str, width: float, height: float, er: float = 4.3, thickness: float = 0.035,
              spacing: float | None = None) -> dict:
    if width <= 0 or height <= 0:
        raise ToolInputError("width and height are positive millimetres.")
    single = microstrip(width, height, er, thickness) if kind == "microstrip" else stripline(width, height, er, thickness)
    out = {"kind": kind, "z0_ohm": round(single["z0"], 2), "e_eff": round(single["e_eff"], 3),
           "delay_ps_per_mm": round(single["delay_ps_per_mm"], 3)}
    if spacing is not None:
        if kind == "microstrip":
            zd = 2 * single["z0"] * (1 - 0.48 * math.exp(-0.96 * spacing / height))
        else:
            zd = 2 * single["z0"] * (1 - 0.347 * math.exp(-2.9 * spacing / height))
        out["zdiff_ohm"] = round(zd, 2)
    return out


def width_for(kind: str, target: float, height: float, er: float, thickness: float,
              spacing: float | None = None) -> float | None:
    """The width giving `target` ohms (differential when `spacing` is given), by bisection."""
    key = "zdiff_ohm" if spacing is not None else "z0_ohm"
    lo, hi = 0.01, 20.0

    def z(w):
        return impedance(kind, w, height, er, thickness, spacing)[key]
    if not (z(hi) <= target <= z(lo)):
        return None
    for _ in range(80):
        mid = (lo + hi) / 2
        if z(mid) > target:
            lo = mid
        else:
            hi = mid
    return round((lo + hi) / 2, 4)


def layer_geometry(board: str | Path, layer: str) -> dict:
    """Height to the nearest plane, εr and copper thickness for `layer`, from the board's stackup."""
    from . import pcb_file  # noqa: PLC0415
    stack = pcb_file.stackup(str(board))["layers"]
    if not stack:
        # No stackup in the file: KiCad's default -- FR4 (εr 4.5), 35 µm copper, the
        # dielectric split evenly between the copper layers.
        pcbnew = pcb_file._pcbnew()
        with pcb_file._LOCK:
            pcb = pcb_file.load(board)
            thick = pcbnew.ToMM(pcb.GetDesignSettings().GetBoardThickness())
            count = pcb.GetCopperLayerCount()
        diel = (thick - 0.035 * count) / (count - 1)
        coppers = ["F.Cu", *[f"In{n}.Cu" for n in range(1, count - 1)], "B.Cu"]
        stack = []
        for n, name in enumerate(coppers):
            stack.append({"name": name, "type": "copper", "thickness_mm": 0.035})
            if n < count - 1:
                stack.append({"name": f"dielectric {n + 1}", "type": "core", "thickness_mm": diel,
                              "dielectric": {"epsilon_r": 4.5}})
        default_note = "No stackup in the file: KiCad's default (FR4 εr 4.5, dielectric split evenly)."
    else:
        default_note = None
    names = [layer_["name"] for layer_ in stack]
    if layer not in names:
        coppers = [n for n, l in zip(names, stack) if l["type"] == "copper"]
        raise ToolInputError(f"No layer {layer!r} in the stackup.", remedy="Copper layers: " + ", ".join(coppers))
    i = names.index(layer)
    me = stack[i]
    t = float(me.get("thickness_mm") or 0.035)

    def side(step):
        h, er = 0.0, []
        j = i + step
        while 0 <= j < len(stack) and stack[j]["type"] != "copper":
            if stack[j]["type"] in ("core", "prepreg") or "dielectric" in str(stack[j]["type"]):
                th = float(stack[j].get("thickness_mm") or 0)
                h += th
                eps = (stack[j].get("dielectric") or {}).get("epsilon_r")
                er.append((float(eps) if eps else 4.5, th))
            j += step
        plane = 0 <= j < len(stack)
        return h, er, plane
    up, er_up, plane_up = side(-1)
    down, er_down, plane_down = side(1)

    def avg(pairs):
        tot = sum(th for _, th in pairs)
        return sum(e * th for e, th in pairs) / tot if tot else 4.5
    if plane_up and plane_down:
        out = {"kind": "stripline", "height_mm": round(up + down + t, 4), "er": round(avg(er_up + er_down), 3),
               "thickness_mm": t, "note": "Plane-to-plane spacing; asymmetric striplines are approximated as symmetric."}
    else:
        h, pairs = (down, er_down) if plane_down else (up, er_up)
        out = {"kind": "microstrip", "height_mm": round(h, 4), "er": round(avg(pairs), 3), "thickness_mm": t}
    if default_note:
        out["stackup"] = default_note
    return out


# --- current capacity (IPC-2221) ------------------------------------------------------


def current_width(current: float | None = None, width: float | None = None, temp_rise: float = 10.0,
                  copper_oz: float = 1.0, internal: bool = False, length_mm: float | None = None,
                  ambient: float = 25.0) -> dict:
    k = 0.024 if internal else 0.048
    t_mil = copper_oz * 1.378
    out = {"temp_rise_c": temp_rise, "copper_oz": copper_oz, "layer": "internal" if internal else "external"}
    if current is not None:
        area = (current / (k * temp_rise ** 0.44)) ** (1 / 0.725)
        need = area / t_mil * 0.0254
        out.update({"current_a": current, "min_width_mm": round(need, 4)})
        if width is not None:
            out.update({"width_mm": width, "width_ok": width >= need - 1e-9})
        else:
            width = need
    elif width is not None:
        area = width / 0.0254 * t_mil
        out.update({"width_mm": width, "max_current_a": round(k * temp_rise ** 0.44 * area ** 0.725, 3)})
    else:
        raise ToolInputError("Give current (to get a width) or width (to get a current).")
    if length_mm and width:
        rho = 1.72e-8 * (1 + 0.00393 * (ambient + temp_rise - 20))
        r = rho * (length_mm / 1000) / ((width / 1000) * (copper_oz * COPPER_MM_PER_OZ / 1000))
        out["resistance_mohm"] = round(r * 1000, 3)
        if current is not None:
            out["voltage_drop_mv"] = round(r * current * 1000, 3)
            out["power_mw"] = round(r * current ** 2 * 1000, 3)
    return out


# --- net lengths ------------------------------------------------------------------------

_PAIR = re.compile(r"^(.*?)(_P|_N|\+|-|P|N)$")


def net_lengths(board: str | Path, nets: list[str] | None = None, current: float | None = None,
                copper_oz: float | None = None) -> dict:
    from . import pcb_file  # noqa: PLC0415
    pcbnew = pcb_file._pcbnew()
    with pcb_file._LOCK:
        pcb = pcb_file.load(board)
        stats: dict[str, dict] = {}
        for t in pcb.GetTracks():
            name = str(t.GetNetname())
            if not name or (nets and name not in nets and name.lstrip("/") not in nets):
                continue
            s = stats.setdefault(name, {"net": name, "length_mm": 0.0, "segments": 0, "vias": 0,
                                        "layers": set(), "resistance_mohm": 0.0, "min_width_mm": None})
            if isinstance(t, pcbnew.PCB_VIA):
                s["vias"] += 1
                continue
            length = pcbnew.ToMM(t.GetLength())
            width = pcbnew.ToMM(t.GetWidth())
            s["length_mm"] += length
            s["segments"] += 1
            s["layers"].add(pcb.GetLayerName(t.GetLayer()))
            s["min_width_mm"] = width if s["min_width_mm"] is None else min(s["min_width_mm"], width)
            oz = copper_oz or 1.0
            if width > 0:
                s["resistance_mohm"] += 1.72e-8 * (length / 1000) / ((width / 1000) * (oz * COPPER_MM_PER_OZ / 1000)) * 1000
    rows = []
    for s in sorted(stats.values(), key=lambda r: -r["length_mm"]):
        row = {**s, "layers": sorted(s["layers"]), "length_mm": round(s["length_mm"], 3),
               "resistance_mohm": round(s["resistance_mohm"], 3)}
        if current:
            row["voltage_drop_mv_worst"] = round(s["resistance_mohm"] * current, 3)
        rows.append(row)
    pairs = []
    by_name = {r["net"]: r for r in rows}
    for name, r in by_name.items():
        m = _PAIR.match(name)
        if not m or m.group(2) not in ("_P", "+", "P"):
            continue
        neg = m.group(1) + {"_P": "_N", "+": "-", "P": "N"}[m.group(2)]
        if neg in by_name:
            n = by_name[neg]
            pairs.append({"pair": m.group(1), "positive": name, "negative": neg,
                          "length_p_mm": r["length_mm"], "length_n_mm": n["length_mm"],
                          "skew_mm": round(abs(r["length_mm"] - n["length_mm"]), 3),
                          "vias_p": r["vias"], "vias_n": n["vias"]})
    out = {"board": str(board), "nets": rows, "diff_pairs": pairs,
           "note": "resistance_mohm sums every segment in series: the worst-case path for a net that branches."}
    if nets:
        missing = [n for n in nets if n not in by_name and f"/{n}" not in by_name]
        if missing:
            out["not_routed"] = missing
    return out


# --- SPICE ------------------------------------------------------------------------------

_ANALYSIS = re.compile(r"^\s*\.(tran|ac|dc|op|noise|tf|disto|pz|sens)\b", re.I | re.M)
# ngspice runs a .control block's commands, `shell` among them, so neither the
# caller's analysis line nor a probe may open one. The schematic's own block
# runs where project code does (stdio, or --trust-project-code), before this
# tool's block, which writes the results; elsewhere it is dropped.
_ONE_ANALYSIS = re.compile(r"\s*\.(tran|ac|dc|op|noise|tf|disto|pz|sens)\b[^\r\n;]*", re.I)
_SAFE_PROBE = re.compile(r"[\w/().#+\-:\[\],~$]+")
_CONTROL_BLOCK = re.compile(r"^\s*\.control.*?(^\s*\.endc[^\n]*$|\Z)", re.I | re.M | re.S)
# "*# command" on a line of the circuit is a command too; "*####" and "*#----" are only comments.
_COMMAND_LINE = re.compile(r"^\s*\*#\s*[^\s#*=+_-][^\n]*$", re.M)
# XSPICE models that start a program (d_process) or load a shared library (d_cosim)
_PROCESS_MODEL = re.compile(r"\bd_(?:process|cosim)\b", re.I)


def _check_spice_inputs(analysis: str | None, probes: list[str] | None) -> None:
    if analysis is not None and not _ONE_ANALYSIS.fullmatch(analysis):
        raise ToolInputError(f"Not a single SPICE analysis line: {analysis!r}.",
                             remedy='Pass one line such as ".op", ".tran 1u 10m", ".ac dec 20 10 1Meg" or ".dc V1 0 5 0.1".')
    bad = [p for p in probes or [] if not _SAFE_PROBE.fullmatch(p.strip())]
    if bad:
        raise ToolInputError(f"Probes must be single vector names: {bad[:5]!r}.",
                             remedy='Use node names ("/OUT", "v(/OUT)"), currents ("i(V1)") or vdb/vp(node).')


# ngspice also runs a .control block found in an .include'd or .lib file, and
# the commands of a .spiceinit in its working directory (the project folder).
# Over stdio that is the user's own project, as in KiCad; over HTTP/SSE those
# files are read here first and refused, and ngspice starts with -n.
# Only the file name counts: ngspice reads the file whatever follows it (a .lib
# section, a comment, stray words), so nothing after it may hide the line.
_INCLUDE = re.compile(r'^\s*\.(?:include|inc|lib)\s+("[^"]+"|\'[^\']+\'|\S+)', re.I | re.M)
_CONTROL_LINE = re.compile(r"^\s*\.(?:control|endc)", re.I | re.M)


def _included_control(deck: str, base: Path) -> list[str]:
    """Files the deck includes, at any depth, that hold a .control block or another way to run a command."""
    found, seen = [], set()
    todo = [(deck, base)]
    while todo:
        text, folder = todo.pop()
        for m in _INCLUDE.finditer(text):
            name = m.group(1).strip("\"'")
            f = Path(name).expanduser()
            for cand in ([f] if f.is_absolute() else [folder / f, base / f]):
                if cand.is_file():
                    key = cand.resolve()
                    if key not in seen:
                        seen.add(key)
                        sub = key.read_text(encoding="utf-8", errors="replace")
                        if _CONTROL_LINE.search(sub) or _COMMAND_LINE.search(sub) or _PROCESS_MODEL.search(sub):
                            found.append(str(key))
                        todo.append((sub, key.parent))
                    break
    return found


def find_ngspice() -> str | None:
    import os  # noqa: PLC0415
    return os.environ.get("KICAD_MCP_NGSPICE") or shutil.which("ngspice")


def simulate(install, schematic: str | Path, analysis: str | None = None, probes: list[str] | None = None,
             points: int = 50, timeout: int = 300, corners: dict | list | None = None, limits: dict | None = None,
             run_control: bool = True) -> dict:
    """Run a schematic (its netlist exported with kicad-cli) or a SPICE netlist file in ngspice (batch).

    `corners` runs it once per set of parameter values; `limits` judges measurements in every run.
    """
    _check_spice_inputs(analysis, probes)
    runs, wanted = corner_list(corners), read_limits(limits)
    ngspice = find_ngspice()
    if not ngspice:
        raise ToolInputError("ngspice is not installed.",
                             remedy="Install it (Gentoo: emerge sci-electronics/ngspice; Debian: apt install ngspice).")
    source = Path(schematic).expanduser()
    with tempfile.TemporaryDirectory(prefix="kicad_mcp_spice_") as folder:
        sim = _Simulation(source, _deck(install, source, Path(folder)), analysis, probes, wanted, run_control)
        if corners is None:
            return sim.report(sim.run(ngspice, {}, Path(folder), timeout), points)
        return sim.over(runs, ngspice, Path(folder), timeout, detail=bool(probes) or not wanted)


def _deck(install, source: Path, tmp: Path) -> str:
    if source.suffix.lower() in NETLISTS:
        if not source.is_file():
            raise ToolInputError(f"No netlist file {source}.")
        deck = source.read_text(encoding="utf-8", errors="replace")
        if re.search(r"^\s*\*\s*ng_script", deck, re.I | re.M):
            raise ToolInputError(f"{source.name} is an ngspice script (*ng_script), not a netlist.",
                                 remedy="Pass a file that describes a circuit.")
        return deck
    cir = tmp / "circuit.cir"
    res = kcli.run_cli(install, ["sch", "export", "netlist", "--format", "spice", "-o", str(cir), str(source)])
    if not cir.is_file():
        raise ToolInputError("kicad-cli could not export the SPICE netlist.", remedy=res.get("stderr", "")[-400:])
    return cir.read_text(encoding="utf-8", errors="replace")


# --- numbers, corners and limits


NETLISTS = {".cir", ".ckt", ".sp", ".spice"}
MAX_CORNERS = 200
_SPICE_NUMBER = re.compile(r"([-+]?(?:\d+\.?\d*|\.\d+)(?:e[-+]?\d+)?)(meg|mil|[tgkmunpf])?[a-z]*", re.I)
_SPICE_SCALE = {"t": 1e12, "g": 1e9, "meg": 1e6, "k": 1e3, "mil": 25.4e-6, "m": 1e-3, "u": 1e-6, "n": 1e-9, "p": 1e-12, "f": 1e-15}
_SAFE_MEASURE = re.compile(r"[\w/().#+\-:\[\],~= \t]+")
_VALUE = r"('[^']*'|\{[^}]*\}|\"[^\"]*\"|[^\s'{\"]+)"


def spice_number(value) -> float:
    """A number as SPICE reads it: 10u, 4.7k, 1meg; m and M are both milli."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return float(value)
    m = _SPICE_NUMBER.fullmatch(value.strip()) if isinstance(value, str) else None
    if not m:
        raise ToolInputError(f"Not a SPICE number: {value!r}.", remedy='Use a number, or one such as "10u", "4.7k" or "1meg".')
    return float(m[1]) * _SPICE_SCALE.get((m[2] or "").lower(), 1.0)


def corner_list(corners: dict | list | None) -> list[dict]:
    """The parameter sets to run: every combination of {"name": [values]}, or a list of sets as given."""
    if corners is None:
        return [{}]
    if isinstance(corners, dict):
        lists = {k: v if isinstance(v, list) else [v] for k, v in corners.items()}
        count = math.prod(len(v) for v in lists.values())
        out = [dict(zip(lists, c)) for c in itertools.product(*lists.values())] if 0 < count <= MAX_CORNERS else []
    else:
        out, count = list(corners), len(corners)
        if any(not isinstance(c, dict) for c in out):
            raise ToolInputError('A list of corners holds one {"name": value} set per corner.')
    if not count or (isinstance(corners, dict) and not corners):
        raise ToolInputError("No corners given.", remedy='Pass {"name": [values]}, or a list of {"name": value} sets.')
    if count > MAX_CORNERS:
        raise ToolInputError(f"{count} corners: at most {MAX_CORNERS} per call.", remedy="Pass a list of the ones that matter.")
    return out


def read_limits(limits: dict | None) -> dict[str, dict]:
    """{"name": {"measure", "min", "max"}} checked, its bounds as numbers. Nothing in it can add a command."""
    out = {}
    for name, given in (limits or {}).items():
        if not re.fullmatch(r"[A-Za-z_]\w*", str(name)):
            raise ToolInputError(f"{name!r} cannot name a measurement: use letters, digits and _.")
        if not isinstance(given, dict) or set(given) - {"measure", "min", "max"}:
            raise ToolInputError(f"{name}: a limit is an object with measure, min and max.")
        measure = given.get("measure")
        if measure is not None and not (isinstance(measure, str) and _SAFE_MEASURE.fullmatch(measure)):
            raise ToolInputError(f"{name}: not a single measurement: {measure!r}.",
                                 remedy='Use ngspice\'s form without the name: "max v(out) from=1u", "when v(out)=2.5", '
                                        '"pp v(out)"; for .op a vector, "v(out)" or "i(V1)".')
        row = {"measure": measure.strip() if measure else None,
               **{k: spice_number(given[k]) for k in ("min", "max") if given.get(k) is not None}}
        if "min" in row and "max" in row and row["min"] > row["max"]:
            raise ToolInputError(f"{name}: min is above max.")
        out[name] = row
    return out


def set_parameters(deck: str, values: dict) -> str:
    """The deck with .param values, or those of plain R, C and L parts, replaced where the main circuit defines them."""
    lines, found, known, depth, in_param = deck.split("\n"), set(), set(), 0, False
    texts = {}
    for name, v in values.items():
        spice_number(v)
        texts[str(name).lower()] = f"{v:.12g}" if isinstance(v, (int, float)) else v.strip()
    for i, line in enumerate(lines):
        s = line.strip().lower()
        if i == 0 or not s or s[0] == "*":
            continue
        depth += s.startswith(".subckt") - s.startswith(".ends")
        in_param = s.startswith(".param") or (in_param and s[0] == "+")
        if depth:
            continue
        if in_param:
            known.update(re.findall(r"(?<![\w.])([a-z_]\w*)\s*=(?!=)", re.sub(r"'[^']*'|\{[^}]*\}", "''", s)))
            for name, text in texts.items():
                pattern = rf"(?<![\w.])({re.escape(name)}\s*=\s*)(?!=){_VALUE}(?=\s*$|\s+[a-z_][\w(),]*\s*=|\s*[;$])"
                line, n = re.subn(pattern, lambda m, text=text: m[1] + text, line, flags=re.I)
                if n:
                    found.add(name)
        elif s[0] in "rcl" and (m := re.match(rf"(\s*(\S+)\s+\S+\s+\S+\s+){_VALUE}(?=\s|$)", line)):
            name = m[2].lower()
            if _SPICE_NUMBER.fullmatch(m[3]) or m[3][0] in "'{":
                known.add(name)
                if name in texts:
                    line = m[1] + texts[name] + line[m.end():]
                    found.add(name)
        lines[i] = line
    if missing := [n for n in values if str(n).lower() not in found]:
        raise ToolInputError(f"The netlist sets no value for {', '.join(map(repr, missing))}.",
                             remedy="Use a .param name or an R, C or L of the main circuit: " + ", ".join(sorted(known)[:40]))
    return "\n".join(lines)


# --- one circuit, run once or over corners


_NOISE = re.compile(r"\s*$|Note: |Circuit: |Doing analysis|No\. of Data|Using SPARSE|Initial Transient|Reducing|Total |"
                    r"DRAM|Maximum ngspice|Current ngspice|ngspice-\d+ done|Warning: .*compat")


class _Simulation:
    def __init__(self, source: Path, deck: str, analysis: str | None, probes: list[str] | None, limits: dict, run_control: bool):
        self.source, self.limits = source, limits
        self.is_netlist = source.suffix.lower() in NETLISTS
        body = "\n".join(ln for ln in deck.splitlines() if ln.strip().lower() != ".end")
        self.blocks = [m.group(0) if m.group(1) else m.group(0).rstrip() + "\n.endc" for m in _CONTROL_BLOCK.finditer(body)]
        body = _CONTROL_BLOCK.sub("", body)  # kept apart: its lines are commands, not circuit elements
        self.ignored = None
        trusted = access.POLICY.project_code
        if not (trusted and run_control):
            body, magic = _COMMAND_LINE.subn("", body)
            if self.blocks or magic:
                what = "netlist" if self.is_netlist else "schematic"
                self.ignored = (f"The {what}'s .control block was left out, as run_control=False asks." if trusted else
                                f"The {what}'s .control block was not run: over HTTP/SSE "
                                "this tool runs only its own, unless the server was started "
                                "with --trust-project-code.")
            self.blocks = []
        if analysis:
            body = _ANALYSIS.sub(lambda m: "* " + m.group(0).strip(), body)
            body += "\n" + analysis.strip()
        if not trusted:
            if _PROCESS_MODEL.search(body):
                raise ToolInputError("The circuit has a d_process or d_cosim model, which starts a program or loads its code.",
                                     remedy="Remove it, or start the server with --trust-project-code.")
            if controlled := _included_control(body, source.parent):
                raise ToolInputError("A model file this schematic includes has a .control block or another way to run "
                                     "commands, which ngspice would follow: " + ", ".join(controlled[:5]),
                                     remedy="Remove the .control ... .endc block from that file; this tool writes the "
                                            "only control block a simulation runs.")
        found = _ANALYSIS.findall(body)
        if not found and not (self.is_netlist and self.blocks):
            raise ToolInputError("No analysis to run.", remedy='Pass analysis, e.g. ".op", ".tran 1u 10m", '
                                 '".ac dec 20 10 1Meg", or put one in a text on the schematic.')
        self.kind = found[-1].lower() if found else None     # None: the netlist's own block does it all
        for name, limit in limits.items():
            measure = limit["measure"]
            if measure and self.kind not in ("tran", "ac", "dc", "op"):
                raise ToolInputError(f"{name}: `measure` works with .tran, .ac, .dc and .op.",
                                     remedy="Pass analysis_command, or leave `measure` out to judge a value the netlist prints.")
            if measure and self.kind == "op" and not re.fullmatch(r"[vi]\([^()\s]+\)", measure, re.I):
                raise ToolInputError(f"{name}: after .op a measure is one vector, v(node) or i(source), not {measure!r}.")
        self.body, self.nodes = body, _nodes(body)
        self.vectors = [_probe(p) for p in probes or [n for n in self.nodes if n.lower() not in ("0", "gnd")][:30]]

    def run(self, ngspice: str, values: dict, tmp: Path, timeout: int) -> dict:
        """ngspice's answer for one set of parameter values: its log, and the files and numbers read from it."""
        data, deck_file = tmp / "out.txt", tmp / "run.cir"
        control = []
        if self.kind:
            control = [".control", "set wr_singlescale", "set wr_vecnames", "set filetype=ascii", "run"]
            if self.kind == "op":
                control.append("print all")
            else:
                control.append(f"wrdata {data} " + " ".join(self.vectors))
                control += [f"meas {self.kind} {n} {v['measure']}" for n, v in self.limits.items() if v["measure"]]
            control.append(".endc")
        body = set_parameters(self.body, values) if values else self.body
        deck_file.write_text("\n".join([body, *self.blocks, *control, ".end"]) + "\n", encoding="utf-8")
        try:
            run = subprocess.run([ngspice, *([] if access.POLICY.project_code else ["-n"]), "-b", str(deck_file)], capture_output=True, text=True, timeout=timeout,
                                 stdin=subprocess.DEVNULL, cwd=self.source.parent,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except subprocess.TimeoutExpired as exc:
            raise ToolInputError(f"ngspice ran past {timeout} s.", remedy="Shorten the analysis or raise timeout.") from exc
        log = run.stdout + run.stderr
        out = {"returncode": run.returncode, "log": log, "stdout": run.stdout, "data": data,
               "errors": [ln.strip() for ln in log.splitlines() if re.search(r"\berror\b", ln, re.I)][:20]}
        if self.kind == "op":
            out["op"] = {m.group(1): float(m.group(2)) for m in
                         re.finditer(r"^\s*([\w/().#+\-:]+)\s*=\s*([-+0-9.eE]+)\s*$", run.stdout, re.M)}
        return out

    def judge(self, run: dict) -> dict:
        """Each measurement's worst value and whether it is within its limits; one not measured never passes."""
        out: dict = {"measurements": {}, "checks": {}}
        margins = {}
        for name, limit in self.limits.items():
            measure = limit["measure"]
            if measure and self.kind == "op":
                inside = measure[2:-1].lower()
                key = inside if measure[0] in "vV" else f"{inside}#branch"
                found = [v for k, v in run["op"].items() if k.lower() == key]
            else:       # a sweep in the netlist's own block prints a name many times: every value counts
                found = [float(v) for v in re.findall(
                    rf"^\s*@?{re.escape(name)}\s*=\s*([-+]?\d+\.?\d*(?:e[-+]?\d+)?)(?![\w.])", run["log"], re.I | re.M)]
            if not found:
                out["checks"][name] = "not measured"
                continue

            def margin(v, limit=limit):
                return min((d for d in (v - limit["min"] if "min" in limit else None,
                                        limit["max"] - v if "max" in limit else None) if d is not None), default=math.inf)
            worst = min(found, key=margin)
            out["measurements"][name] = worst
            if "min" in limit or "max" in limit:
                margins[name] = margin(worst)
                out["checks"][name] = "pass" if margins[name] >= 0 else "fail"
        out["verdict"] = _verdict(out["checks"].values())
        return {**out, "margins": margins}

    def report(self, run: dict, points: int) -> dict:
        out = {"netlist" if self.is_netlist else "schematic": str(self.source), "analysis": self.kind, "deck": self.body[-4000:],
               "nodes": self.nodes, "ngspice_returncode": run["returncode"], "errors": run["errors"]}
        if self.ignored:
            out["schematic_control_ignored"] = self.ignored
        if self.blocks:
            out["schematic_control"] = "\n".join(self.blocks)[-2000:]
        if self.is_netlist and self.blocks:
            said = "\n".join(ln for ln in run["stdout"].splitlines() if not _NOISE.match(ln))
            out["control_output"] = said[-6000:]
        if self.kind == "op":
            out["operating_point"] = run["op"]
        elif self.kind and run["data"].is_file():
            out["results"] = _read_wrdata(run["data"], self.kind, points)
        elif self.kind:
            out["log"] = run["log"][-3000:]
        if self.kind and self.blocks and not (out.get("operating_point") or out.get("results")):
            out["hint"] = ("No results: the schematic's .control block (schematic_control) ran first and may "
                           "have quit ngspice or changed its output. Remove quit/exit from it, or pass "
                           "run_control=False to leave the block out of this simulation.")
        if self.limits:
            judged = self.judge(run)
            out.update({k: judged[k] for k in ("measurements", "checks", "verdict")})
        return out

    def over(self, corners: list[dict], ngspice: str, tmp: Path, timeout: int, detail: bool) -> dict:
        for values in corners:
            set_parameters(self.body, values)      # a wrong name is an error at once, not one per corner

        def one(numbered) -> tuple[dict, dict]:
            k, values = numbered
            folder = tmp / f"corner{k}"
            folder.mkdir()
            row: dict = {"values": values}
            try:
                run = self.run(ngspice, values, folder, timeout)
            except ToolInputError as exc:
                return {**row, "error": exc.message, "verdict": "not measured"}, {}
            judged = self.judge(run) if self.limits else {}
            row.update({k: v for k, v in judged.items() if k != "margins"})
            if detail and self.kind == "op":
                row["operating_point"] = run["op"]
            elif detail and self.kind and run["data"].is_file():
                read = _read_wrdata(run["data"], self.kind, 2).get("signals", {})
                row["signals"] = {n: {k: v for k, v in sig.items() if k != "series"} for n, sig in read.items()}
            if run["errors"]:
                row["errors"] = run["errors"][:5]
            return row, judged.get("margins", {})

        # The netlist's own block may write files beside it: then one run at a time.
        with ThreadPoolExecutor(1 if self.blocks else 4) as pool:
            done = list(pool.map(one, enumerate(corners)))
        rows = [row for row, _ in done]
        out = {"netlist" if self.is_netlist else "schematic": str(self.source), "analysis": self.kind,
               "corner_count": len(rows)}
        if self.ignored:
            out["schematic_control_ignored"] = self.ignored
        if self.blocks:
            out["schematic_control"] = "\n".join(self.blocks)[-2000:]
        if self.limits:
            verdicts = [r["verdict"] for r in rows]
            out.update(verdict=_verdict(verdicts), failed_corners=verdicts.count("fail"),
                       unmeasured_corners=sum("not measured" in (r["verdict"], *r.get("checks", {}).values()) for r in rows))
            out["worst"], out["range"] = {}, {}
            for name, limit in self.limits.items():
                seen = [(margins.get(name, math.inf), k) for k, (row, margins) in enumerate(done)
                        if name in row.get("measurements", {})]
                if not seen:
                    continue
                measured = [rows[k]["measurements"][name] for _, k in seen]
                out["range"][name] = [min(measured), max(measured)]
                margin, k = min(seen)
                if margin != math.inf:
                    out["worst"][name] = {"value": rows[k]["measurements"][name], "margin": margin, "corner": rows[k]["values"],
                                          **{b: limit[b] for b in ("min", "max") if b in limit}}
        out["corners"] = rows
        return out


def _verdict(checks) -> str:
    checks = list(checks)
    return "fail" if "fail" in checks else "not measured" if "not measured" in checks else "pass"


_FUNCS = {"vdb": "db", "vm": "mag", "vp": "ph", "vr": "real", "vi": "imag"}


def _probe(p: str) -> str:
    """v(node), i(V1), or vdb/vm/vp/vr/vi(node) written as db(v(node)) etc., which ngspice parses with '/' in names."""
    p = p.strip()
    m = re.fullmatch(r"(vdb|vm|vp|vr|vi)\((.+)\)", p, re.I)
    if m:
        return f"{_FUNCS[m.group(1).lower()]}(v({m.group(2)}))"
    return p if "(" in p else f"v({p})"


def _nodes(deck: str) -> list[str]:
    nodes, depth = set(), 0
    for ln in deck.splitlines()[1:]:                  # the first line is the title
        s = ln.strip()
        depth += s.lower().startswith(".subckt") - s.lower().startswith(".ends")
        if depth or not s or s[0] in "*." or s.startswith("+"):
            continue
        tok = [t for t in s.split() if t.lower() != "params:"]
        kind = tok[0][0].upper()
        count = {"R": 2, "C": 2, "L": 2, "V": 2, "I": 2, "D": 2, "Q": 3, "J": 3, "M": 4, "E": 4, "G": 4,
                 "F": 2, "H": 2, "B": 2, "S": 4, "W": 2, "K": 0}.get(kind, 0)
        if kind == "X":
            nodes.update([t for t in tok[1:] if "=" not in t][:-1])
        else:
            nodes.update(tok[1:1 + count])
    return sorted(nodes)


def _read_wrdata(path: Path, kind: str, points: int) -> dict:
    rows = [ln.split() for ln in path.read_text().splitlines() if ln.strip()]
    if not rows:
        return {}
    header = rows[0] if not _isnum(rows[0][0]) else None
    data = [list(map(float, r)) for r in rows[1 if header else 0:] if all(_isnum(x) for x in r)]
    if not data:
        return {}
    names = header[1:] if header else [f"v{i}" for i in range(1, len(data[0]))]
    xs = [r[0] for r in data]
    out = {"x": "time_s" if kind == "tran" else ("frequency_hz" if kind == "ac" else "sweep"),
           "x_range": [xs[0], xs[-1]], "samples": len(data), "signals": {}}
    step = max(1, len(data) // max(points, 2))
    for i, name in enumerate(names, start=1):
        if i >= len(data[0]):
            break
        ys = [r[i] for r in data]
        sig = {"min": min(ys), "max": max(ys), "final": ys[-1], "initial": ys[0],
               "series": [[xs[j], ys[j]] for j in range(0, len(ys), step)]}
        if kind == "tran":
            sig["average"] = sum(ys) / len(ys)
            sig["peak_to_peak"] = sig["max"] - sig["min"]
        out["signals"][name] = sig
    return out


def _isnum(s: str) -> bool:
    try:
        float(s)
        return True
    except ValueError:
        return False
