"""Test fixture files for the production package, read from the test points a board already has.

`survey` decides how each test point can be reached: by the nails of a bottom
bed, by a flying probe, or not at all. It applies the spacing rules that
place_bottom_test_points places with, so a board finished by that tool is
reported the way it was planned. `make` writes the point list, the net coverage
of each method, a drawing per method and side, and KiCad's IPC-D-356 netlist.
"""

from __future__ import annotations

import csv
import datetime
from math import dist, isfinite
from pathlib import Path

import shapely as g

from . import assembly_doc as doc, board_edit as be, fab, layout_review as lr, pcb_file
from .errors import ToolInputError

BED, FLYING, NONE = "bed_of_nails", "flying_probe", "none"

#: Named and valued like place_bottom_test_points' parameters.
CRITERIA = {"pitch_mm": 2.54, "edge_mm": 3.0, "component_gap_mm": 5.0,
            "probe_pitch_mm": 1.27, "probe_edge_mm": 1.0, "probe_gap_mm": 1.0}

#: Spring probe sizes are named after the closest centres they can be mounted at.
NAILS = ((2.54, "100 mil"), (1.905, "75 mil"), (1.27, "50 mil"))

TEXT = {
    "it": {
        "points": "punti_test", "coverage": "copertura_test", "map": "mappa_fixture",
        "points_header": ["Riferimento", "Rete", "X (mm)", "Y (mm)", "Lato", "Diametro (mm)", "Accesso",
                          "Ago vicino (mm)", "Ago", "Motivo"],
        "coverage_header": ["Rete", "Letto d'aghi", "Sonde mobili"],
        (BED, "Bottom"): "LETTO D'AGHI - BOTTOM", (FLYING, "Bottom"): "SONDE MOBILI - BOTTOM",
        (FLYING, "Top"): "SONDE MOBILI - TOP", "count": "punti: {}",
    },
    "en": {
        "points": "test_points", "coverage": "test_coverage", "map": "fixture_map",
        "points_header": ["Reference", "Net", "X (mm)", "Y (mm)", "Side", "Diameter (mm)", "Access",
                          "Nearest nail (mm)", "Nail", "Reason"],
        "coverage_header": ["Net", "Bed of nails", "Flying probe"],
        (BED, "Bottom"): "BED OF NAILS - BOTTOM", (FLYING, "Bottom"): "FLYING PROBE - BOTTOM",
        (FLYING, "Top"): "FLYING PROBE - TOP", "count": "points: {}",
    },
}


def nail(gap: float | None) -> str:
    """The largest standard nail that fits `gap` mm from its neighbour; "" when none does."""
    if gap is None:
        return NAILS[0][1]
    return next((name for pitch, name in NAILS if gap >= pitch - 1e-6), "")


def criteria(given: dict | bool | None) -> dict:
    """The default spacing rules with the caller's own over them."""
    given = given if isinstance(given, dict) else {}
    unknown = sorted(set(given) - set(CRITERIA))
    if unknown:
        raise ToolInputError(f"Unknown fixture criteria: {', '.join(unknown)}.",
                             remedy="Use " + ", ".join(CRITERIA))
    for name, value in given.items():
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value) or value < 0:
            raise ToolInputError(f"{name} must be a distance in mm.")
    return {**CRITERIA, **given}


def _is_test_point(fp) -> bool:
    return len(list(fp.Pads())) == 1 and (
        fp.GetReference().startswith("TP") or str(fp.GetFPID().GetLibItemName()).startswith("TestPoint"))


def survey(board: Path, rules: dict) -> dict | None:
    """Every test point with how it can be reached, and the nets to cover; None without test points.

    X and Y are KiCad board coordinates (mm, Y down).
    """
    with pcb_file._LOCK:
        api, pcb = pcb_file._pcbnew(), pcb_file.load(board)
        points, bodies, holes = [], {"Top": [], "Bottom": []}, []
        for fp in pcb.GetFootprints():
            if not _is_test_point(fp):
                bodies["Bottom" if fp.IsFlipped() else "Top"].append(g.box(*be._box(fp)))
                for pad in fp.Pads():
                    if pad.GetAttribute() == api.PAD_ATTRIB_NPTH:
                        holes.append((*lr.xy(pad.GetPosition()), pad.GetDrillSize().x / 1e6))
                continue
            pad, = fp.Pads()
            # a through-hole point is met from below, where the nails are
            bottom = pad.IsOnLayer(api.B_Cu)
            copper, mask = (api.B_Cu, api.B_Mask) if bottom else (api.F_Cu, api.F_Mask)
            size = pad.GetSize(copper)
            x, y = lr.xy(pad.GetPosition())
            points.append({"reference": fp.GetReference(), "net": str(pad.GetNetname()), "x": x, "y": y,
                           "side": "Bottom" if bottom else "Top", "diameter": min(size.x, size.y) / 1e6,
                           "access": NONE, "reason": "" if pad.IsOnLayer(mask) else "solder mask"})
        if not points:
            return None
        nets = sorted(str(n.GetNetname()) for n in pcb.GetNetsByNetcode().values()
                      if n.GetNetCode() > 0 and n.GetNetname() and not n.GetNetname().startswith("unconnected-"))
        _, area = lr.layout(board)
    points.sort(key=lambda p: fab._ref_key(p["reference"]))
    blocked = {side: g.union_all(boxes) for side, boxes in bodies.items()}
    chosen: list[dict] = []

    def refusal(p, pitch, edge, gap):
        pad = g.Point(p["x"], p["y"]).buffer(p["diameter"] / 2)
        if not area.buffer(-edge).covers(pad):
            return "edge"
        if not blocked[p["side"]].is_empty and pad.distance(blocked[p["side"]]) < gap:
            return "component"
        # the nanometre lets points placed exactly at the pitch pass
        if any(q["side"] == p["side"] and dist((p["x"], p["y"]), (q["x"], q["y"])) < pitch - 1e-6 for q in chosen):
            return "pitch"
        return ""

    for access, sides, prefix in ((BED, ("Bottom",), ""), (FLYING, ("Bottom", "Top"), "probe_")):
        limits = (rules[f"{prefix}pitch_mm"], rules[f"{prefix}edge_mm"],
                  rules["probe_gap_mm" if prefix else "component_gap_mm"])
        # one point per net first: a net's second point must not take another net's room
        for first in (True, False):
            for p in points:
                if p["access"] != NONE or p["side"] not in sides or p["reason"] == "solder mask":
                    continue
                if first and (not p["net"] or any(q["net"] == p["net"] for q in chosen)):
                    continue
                p["reason"] = refusal(p, *limits)
                if not p["reason"]:
                    p["access"] = access
                    chosen.append(p)
    nails = [p for p in points if p["access"] == BED]
    for p in points:
        others = [dist((p["x"], p["y"]), (q["x"], q["y"])) for q in nails if q is not p]
        p["gap"] = min(others, default=None) if p["access"] == BED else None
        p["nail"] = nail(p["gap"]) if p["access"] == BED else ""
    return {"points": points, "nets": nets, "area": area, "holes": holes}


def _coverage(found: dict, methods: tuple[str, ...]) -> tuple[dict[str, list[str]], dict]:
    by_net: dict[str, list[str]] = {net: [] for net in found["nets"]}
    for p in found["points"]:
        if p["access"] in methods and p["net"] in by_net:
            by_net[p["net"]].append(p["reference"])
    covered = sum(bool(refs) for refs in by_net.values())
    return by_net, {"covered": covered, "total": len(by_net),
                    "coverage_percent": round(100 * covered / len(by_net), 1) if by_net else 0.0,
                    "uncovered": [net for net, refs in by_net.items() if not refs]}


def _write(path: Path, header: list[str], rows: list[list]) -> str:
    with path.open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(header)
        w.writerows(rows)
    return str(path)


def _drawing(found: dict, points: list[dict], mirror: bool):
    """The outline, the mounting holes and `points` with their references, 3000 px on the long side."""
    Image, _, ImageDraw, _, _ = doc._pil()
    x0, y0, x1, y1 = found["area"].bounds
    scale = 3000 / max(x1 - x0, y1 - y0)
    pad = 160
    img = Image.new("RGB", (int((x1 - x0) * scale) + 2 * pad, int((y1 - y0) * scale) + 2 * pad), "white")
    draw = ImageDraw.Draw(img)

    def at(x, y):
        return pad + ((x1 - x) if mirror else (x - x0)) * scale, pad + (y - y0) * scale

    def disk(x, y, diameter, **style):
        cx, cy = at(x, y)
        r = max(diameter / 2 * scale, 4)
        draw.ellipse((cx - r, cy - r, cx + r, cy + r), **style)
        return cx, cy, r

    for shape in getattr(found["area"], "geoms", [found["area"]]):
        for ring in (shape.exterior, *shape.interiors):
            draw.line([at(x, y) for x, y in ring.coords], fill="black", width=6)
    for x, y, diameter in found["holes"]:
        disk(x, y, diameter, outline=(120, 120, 120), width=5)
    font = doc._font(True, int(min(64, max(40, 1.6 * scale))))
    for p in points:
        cx, cy, r = disk(p["x"], p["y"], p["diameter"], fill=(200, 30, 30))
        draw.text((cx, cy - r - 4), p["reference"], font=font, fill="black", anchor="mb")
    return img.convert("RGBA")


def make(install, board: Path, folder: Path, language: str, given: dict | bool | None) -> tuple[dict, dict] | None:
    """Write the fixture files into `folder`: (files, summary), or None when the board has no test points."""
    rules = criteria(given)
    found = survey(board, rules)
    if found is None:
        return None
    t = TEXT[language]
    folder.mkdir(parents=True, exist_ok=True)
    stem = board.stem
    bed, bed_summary = _coverage(found, (BED,))
    # a flying probe reaches the nails' points as well
    flying, flying_summary = _coverage(found, (BED, FLYING))
    files = {
        "fixture_points": _write(folder / f"{stem}_{t['points']}.csv", t["points_header"],
                                 [[p["reference"], p["net"], round(p["x"], 4), round(-p["y"], 4), p["side"],
                                   round(p["diameter"], 4), p["access"], "" if p["gap"] is None else round(p["gap"], 3),
                                   p["nail"], p["reason"]] for p in found["points"]]),
        "fixture_coverage": _write(folder / f"{stem}_{t['coverage']}.csv", t["coverage_header"],
                                   [[net, " ".join(bed[net]), " ".join(flying[net])] for net in found["nets"]]),
    }
    words = doc.TEXT[language]
    sub = f"{stem} - {datetime.date.today().strftime(words['date'])} - {words['scale']}"
    pages = []
    for access, side in ((BED, "Bottom"), (FLYING, "Bottom"), (FLYING, "Top")):
        shown = [p for p in found["points"] if p["access"] == access and p["side"] == side]
        if shown:
            line = f"{sub} - {t['count'].format(len(shown))}" + (f" - {words['bottom']}" if side == "Bottom" else "")
            pages.append(doc._page(t[access, side], line, _drawing(found, shown, side == "Bottom")))
    if pages:
        files["fixture_map"] = str(doc._save(pages, folder / f"{stem}_{t['map']}.pdf"))
    summary = {"test_points": len(found["points"]), BED: bed_summary, FLYING: flying_summary,
               "unreachable": [{"reference": p["reference"], "net": p["net"], "reason": p["reason"]}
                               for p in found["points"] if p["access"] == NONE],
               "criteria": rules}
    netlist = fab.export_pcb(install, board, "ipcd356", folder / f"{stem}.d356")
    if netlist["ok"]:
        files["fixture_netlist"] = netlist["output_file"]
    else:
        summary["netlist_error"] = (netlist["stderr"] or netlist["stdout"])[:300]
    return files, summary
