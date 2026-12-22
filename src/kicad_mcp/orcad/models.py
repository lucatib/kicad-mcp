"""3D models for footprints read from OrCAD Layout.

Layout keeps no 3D data, so each Layout footprint borrows the model of a
KiCad library footprint for the same package: the one footprints.map_footprint
names from the OrCAD footprint name, or else one of the kind its name hints at
(_HINTS) whose pads sit where the Layout footprint's do. Only models KiCad has
installed count. The model goes on with the turn and shift that bring the KiCad
footprint's pads onto the Layout pads, found by their numbers (or, where the
numbering differs, by position in quarter turns). A candidate whose pads do not
land within tolerance lends nothing: no model is better than one in the wrong
place.
"""

from __future__ import annotations

import math
import re
from functools import lru_cache
from pathlib import Path

from .footprints import map_footprint

_PAD = re.compile(r'\(pad\s+"([^"]*)"\s+(\w+)\s+\w+\s*\(at\s+([-\d.]+)\s+([-\d.]+)')
_MODEL = re.compile(r'\(model\s+"([^"]+)"(.*?)\n\t\)', re.S)
_XYZ = re.compile(r'\((offset|scale|rotate)\s*\(xyz\s+([-\d.e]+)\s+([-\d.e]+)\s+([-\d.e]+)\s*\)\s*\)')

TOL_THT = 0.35      # mm: a lead must still reach its hole
TOL_SMD = 1.6       # mm: Layout's hand-solder pads run well past the package

# Where to look for a Layout name no rule maps: the libraries a match is believable
# in (or "library:start of the name"), and words that make one footprint there
# likelier than another.
_HINTS = [
    (r"DSUB", ["Connector_Dsub"], ["Horizontal", "Female"]),
    (r"TO220", ["Package_TO_SOT_THT"], ["Vertical"]),
    (r"KBU", ["Diode_THT"], ["KBU"]),
    (r"RELAY", ["Relay_THT"], ["Finder"]),
    (r"DIPSW", ["Button_Switch_THT"], ["Slide"]),
    (r"B3F|B3S", ["Button_Switch_THT", "Button_Switch_SMD"], ["Omron_B3F-40", "B3S"]),
    (r"^(0612|1220|0603|1206)[/_]?\d+P", ["Resistor_SMD"], ["Convex"]),
    (r"^SM/SOT23", ["Package_TO_SOT_SMD"], ["SOT-23"]),
    (r"^SM/SOT223", ["Package_TO_SOT_SMD"], ["SOT-223"]),
    (r"^SM/SOD80", ["Diode_SMD"], ["MiniMELF"]),
    (r"^SOG|SOIC", ["Package_SO"], ["SOIC"]),
    (r"QUAD|QFP", ["Package_QFP"], ["LQFP"]),
    (r"MODU2|WALCON|IDC", ["Connector_IDC", "Connector_PinHeader_2.54mm"], ["IDC-Header", "Vertical"]),
    (r"POLCON\.156", ["Connector_Molex", "Connector_JST"], ["KK-396", "Vertical"]),
    (r"POLCON\.080", ["Connector_JST"], ["PH", "Vertical"]),
    (r"MODU1", ["Connector_JST"], ["VH", "Vertical"]),
    (r"CVILUX", ["Connector_Molex"], ["Mini-Fit", "Vertical"]),
    (r"COMBICON", ["Connector_Phoenix_MC", "TerminalBlock_Phoenix"], ["Vertical"]),
    (r"POLCON\.100|BLKCON\.100|LEOCO\.100", ["Connector_PinHeader_2.54mm", "Connector_Molex"], ["Vertical"]),
    (r"MKDS|TERM", ["TerminalBlock_Phoenix", "TerminalBlock"], ["MKDS"]),
    (r"TELE|RJ", ["Connector_RJ"], ["Amphenol"]),
    (r"XTAL", ["Crystal"], ["HC49"]),
    (r"FUSE", ["Fuse"], ["Fuseholder"]),
    (r"^RAD/", ["Capacitor_THT"], ["C_Disc"]),
    (r"^IT/", ["Inductor_THT:L_Toroid"], []),
    (r"DISSIP|HEATSINK", ["Heatsink"], []),
    (r"BAT|LITIO", ["Battery"], []),
    (r"^SIP/TM", ["Resistor_THT"], ["R_Array_SIP"]),
    (r"^TO92|^TO226", ["Package_TO_SOT_THT"], ["TO-92"]),
    (r"^TO18", ["Package_TO_SOT_THT"], ["TO-18"]),
    (r"^TO126", ["Package_TO_SOT_THT"], ["TO-126", "Vertical"]),
    (r"MULTIWATT|HEPTAWATT", ["Package_TO_SOT_THT"], ["Vertical"]),
    (r"D2PAK", ["Package_TO_SOT_SMD"], ["TO-263"]),
    (r"DPAK", ["Package_TO_SOT_SMD", "Package_TO_SOT_THT"], ["TO-252", "TO-251", "TabDown"]),
    (r"^SO\.", ["Package_SO"], ["SOIC"]),
    (r"^TSOP|^VSO", ["Package_SO"], []),
    (r"^PLCC", ["Package_LCC"], ["PLCC"]),
    (r"^SOT110", ["Package_SIP"], []),
    (r"^VRES|^POT", ["Potentiometer_THT"], ["Vertical"]),
    (r"8P4R", ["Resistor_SMD"], ["R_Array"]),
    (r"GBU|GBL|WXXG", ["Diode_THT"], ["Diode_Bridge"]),
    (r"^G[26]R", ["Relay_THT"], []),
    (r"DSP7SEG", ["Display_7Segment"], []),
    (r"LED[/_]PLCC|LED[/_]RGB", ["LED_SMD"], []),
    (r"^SFE", ["Crystal"], []),
    (r"^TRALIM", ["Converter_ACDC"], []),
]

_PIN = re.compile(r"^(?!0$)[A-Z]{0,2}\d+$", re.I)    # a pin, not a mounting hole ("", "0", "MP", "Hole9")


def pads(text: str) -> list[tuple[str, bool, float, float]]:
    """(number, through-hole, x, y) of each pad in a .kicad_mod text."""
    return [(n, kind in ("thru_hole", "np_thru_hole"), float(x), float(y)) for n, kind, x, y in _PAD.findall(text)]


def _models(text: str) -> list[dict]:
    out = []
    for path, body in _MODEL.findall(text):
        m = {"path": path, "offset": (0.0, 0.0, 0.0), "scale": (1.0, 1.0, 1.0), "rotate": (0.0, 0.0, 0.0)}
        for key, *v in _XYZ.findall(body):
            m[key] = tuple(float(a) for a in v)
        out.append(m)
    return out


@lru_cache(maxsize=2)
def _library(root: str) -> dict[str, tuple[list, list[dict]]]:
    """'Lib:Name' -> (pads, models) of every installed footprint whose model files are there.

    KiCad's footprints name models it does not ship. Where the whole model
    folder is missing (a package of its own on Linux) every name is kept.
    """
    out = {}
    shapes = Path(root).parent / "3dmodels"
    installed = {f"{f.parent.name}/{f.name}" for f in shapes.glob("*.3dshapes/*")} if shapes.is_dir() else None
    for f in Path(root).glob("*.pretty/*.kicad_mod"):
        text = f.read_text(encoding="utf-8", errors="replace")
        if "(model" in text:
            found = [m for m in _models(text)
                     if installed is None or "/".join(m["path"].split("/")[-2:]) in installed]
            if found:
                out[f"{f.parent.stem}:{f.stem}"] = (pads(text), found)
    return out


def _fit_numbered(ours, theirs):
    """Rigid turn (radians, y down) and shift taking their pins onto ours by number; worst miss in mm."""
    a = {n: (x, y) for n, _, x, y in theirs if _PIN.match(n)}
    b = {n: (x, y) for n, _, x, y in ours if _PIN.match(n)}
    if len(b) < 2 or set(a) != set(b):
        return None
    keys = sorted(b)
    return _fit([a[k] for k in keys], [b[k] for k in keys])


def _fit(P, Q):
    n = len(P)
    cx, cy = sum(p[0] for p in P) / n, sum(p[1] for p in P) / n
    dx, dy = sum(q[0] for q in Q) / n, sum(q[1] for q in Q) / n
    c = s = 0.0
    for (px, py), (qx, qy) in zip(P, Q):
        ax, ay, bx, by = px - cx, py - cy, qx - dx, qy - dy
        c += ax * bx + ay * by
        s += ax * by - ay * bx
    th = math.atan2(s, c) if (c or s) else 0.0
    co, si = math.cos(th), math.sin(th)
    tx, ty = dx - (co * cx - si * cy), dy - (si * cx + co * cy)
    worst = max(math.hypot(co * px - si * py + tx - qx, si * px + co * py + ty - qy) for (px, py), (qx, qy) in zip(P, Q))
    return th, (tx, ty), worst


def _fit_unnumbered(ours, theirs):
    """Quarter turns about the pad centroids, each pad to the nearest: for footprints numbered otherwise."""
    if len(ours) != len(theirs) or len(ours) < 3:
        return None
    P = [(x, y) for *_, x, y in theirs]
    Q = [(x, y) for *_, x, y in ours]
    n = len(P)
    cx, cy = sum(p[0] for p in P) / n, sum(p[1] for p in P) / n
    dx, dy = sum(q[0] for q in Q) / n, sum(q[1] for q in Q) / n
    best = None
    for k in range(4):
        th = k * math.pi / 2
        co, si = round(math.cos(th)), round(math.sin(th))
        moved = [(co * (px - cx) - si * (py - cy) + dx, si * (px - cx) + co * (py - cy) + dy) for px, py in P]
        worst = max(min(math.hypot(mx - qx, my - qy) for mx, my in moved) for qx, qy in Q)
        worst = max(worst, max(min(math.hypot(mx - qx, my - qy) for qx, qy in Q) for mx, my in moved))
        if best is None or worst < best[2]:
            best = (th, (dx - (co * cx - si * cy), dy - (si * cx + co * cy)), worst)
    return best


def _hint(name: str) -> tuple[list[str], list[str]]:
    n = name.upper()
    for pattern, libs, words in _HINTS:
        if re.search(pattern, n):
            return libs, words
    return [], []


def find(name: str, our_pads, root: str, symbol: str = "", reference: str = ""):
    """(KiCad footprint, models placed for our footprint, worst miss in mm) or None."""
    if not our_pads:
        return None
    lib = _library(root)
    tol = TOL_THT if any(p[1] for p in our_pads) else TOL_SMD
    mapped = map_footprint(name, symbol, root)[0]
    if mapped in lib:
        hit = _try(mapped, lib[mapped], our_pads, tol)
        if hit:
            return hit
    libs, words = _hint(name)
    if libs == ["Resistor_THT"] and reference and not reference.upper().startswith("R"):
        libs, words = ["Connector_PinHeader_2.54mm"], ["Vertical"]     # a connector on a resistor network's row
    pins = {p[0] for p in our_pads if _PIN.match(p[0])}
    if not libs:
        return None             # pads alone fit any part: only a name can tell which
    best = None
    for key, entry in lib.items():
        if not any(key.startswith(lib if ":" in lib else lib + ":") for lib in libs):
            continue
        if len(entry[0]) != len(our_pads) and {p[0] for p in entry[0] if _PIN.match(p[0])} != pins:
            continue
        hit = _try(key, entry, our_pads, min(tol, TOL_THT))
        if hit and (best is None or _rank(hit, words) < _rank(best, words)):
            best = hit
    return best


def _rank(hit, words: list[str]):
    key, _, worst = hit
    return (-sum(w.upper() in key.upper() for w in words), round(worst, 1), len(key))


def _try(key, entry, our_pads, tol):
    theirs, models = entry
    fit = _fit_numbered(our_pads, theirs)
    if not fit or fit[2] > tol:
        fit = _fit_unnumbered(our_pads, theirs)
    if not fit or fit[2] > tol:
        return None
    return key, place(models, fit), fit[2]


def place(models: list[dict], fit) -> list[dict]:
    """The library footprint's models, turned and shifted as its pads were (footprint y down, model y up)."""
    th, (tx, ty), _ = fit
    co, si = math.cos(th), math.sin(th)
    out = []
    for m in models:
        ox, oy, oz = m["offset"]
        fx, fy = ox, -oy                                  # model offset in footprint axes
        nx, ny = co * fx - si * fy + tx, si * fx + co * fy + ty
        rx, ry, rz = m["rotate"]
        out.append({**m, "offset": (round(nx, 4), round(-ny, 4), oz),
                    "rotate": (rx, ry, round(rz + math.degrees(th), 3) % 360)})
    return out


def for_instance(models, library, placed, *, bottom=False, thickness=1.6):
    """Align a cached library model with the actual footprint's local pad axes.

    KiCad already flips back-side models. Undo that reflection on the target
    pads before fitting. Some Layout THT instances instead mirror their pins
    on the front (e.g. a DIP mounted underneath another IC).
    """
    if bottom:
        placed = [(n, t, x, -y) for n, t, x, y in placed]
    if library == placed:
        return models
    fit = _fit_numbered(placed, library)
    if fit is None:
        return models if sorted(p[2:] for p in placed) == sorted(p[2:] for p in library) else []
    if fit[2] <= TOL_THT:
        return place(models, fit)
    if not all(t for _, t, _, _ in library + placed):
        return []
    fit = _fit_numbered(placed, [(n, t, -x, y) for n, t, x, y in library])
    if fit[2] > TOL_THT:
        return []
    flipped = []
    for model in models:
        x, y, z = model["offset"]
        rx, ry, rz = model["rotate"]
        flipped.append({**model, "offset": (-x, y, -thickness - z),
                        "rotate": (rx, (ry + 180) % 360, -rz)})
    return place(flipped, fit)
