"""Import a part from its LCSC number: schematic symbol, footprint and 3D model,
converted from the JLCEDA/EasyEDA official library into the project's own
KiCad libraries, ready to place.

Source: JLCEDA/EasyEDA official library (https://lceda.cn/, https://easyeda.com).
Every symbol and footprint written here says so in its description and in a
"Source" field, as that library's terms ask.

EasyEDA stores both drawings in units of 10 mil (0.254 mm), from the origin in
the document head; schematic y grows downward (KiCad symbols upward), board y
downward as in KiCad. 3D models (OBJ and STEP, millimetres) are centred on
their own origin; the footprint's outline3D node says where the centre goes
and how far the body sits from the board.
"""

from __future__ import annotations

import json
import math
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from . import hierarchy, sexpr
from .errors import ToolInputError
from .schematic import EDIT_LOCK
from .library import _before_close, _inline, _parse, _read, _usable, _with_entry, _with_symbol
from .sexpr import Sym, make
from .symbols import resolve_tables

API = os.environ.get("KICAD_MCP_EASYEDA_URL", "https://easyeda.com/api/products/{code}/components?version=6.4.19.5")
STEP_URL = "https://modules.easyeda.com/qAxj6KHrDKw4blvCG8QJPs7Y/{uuid}"
OBJ_URL = "https://modules.easyeda.com/3dmodel/{uuid}"
SOURCE = "JLCEDA/EasyEDA official library (https://lceda.cn/, https://easyeda.com)"
U = 0.254  # mm per EasyEDA unit
GRID = 1.27

FP_LAYERS = {"1": "F.Cu", "2": "B.Cu", "3": "F.SilkS", "4": "B.SilkS", "5": "F.Paste", "6": "B.Paste",
             "7": "F.Mask", "8": "B.Mask", "10": "Edge.Cuts", "12": "Cmts.User", "13": "F.Fab", "14": "B.Fab",
             "15": "Dwgs.User", "99": "F.Fab", "101": "F.Fab"}
PIN_TYPES = {"0": "passive", "1": "input", "2": "output", "3": "bidirectional", "4": "power_in"}


_CACHE: dict[str, bytes] = {}


def _get(url: str, binary: bool = False, timeout: int = 30):
    if url in _CACHE:
        data = _CACHE[url]
        return data if binary else json.loads(data.decode("utf-8"))
    req = urllib.request.Request(url, headers={"User-Agent": "kicad-mcp/0.3", "Accept": "*/*"})
    host = urllib.parse.urlparse(url).netloc
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed https hosts
                data = resp.read()
            break
        except urllib.error.HTTPError as exc:
            # EasyEDA throttles bursts with 403/429: wait and ask again.
            if exc.code in (403, 429, 500, 502, 503, 504) and attempt < 3:
                time.sleep(2 * 2 ** attempt)
                continue
            raise ToolInputError(f"{host} answered {exc.code}.",
                                 remedy="Check the LCSC number; after many imports in a row EasyEDA "
                                        "throttles for a minute or two, so try again shortly.") from exc
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ToolInputError(f"Could not reach {host}: {exc}",
                                 remedy="Check the internet connection and try again.") from exc
    if len(_CACHE) > 200:
        _CACHE.clear()
    _CACHE[url] = data
    return data if binary else json.loads(data.decode("utf-8"))


def fetch(code: str) -> dict:
    code = code.strip().upper()
    if not re.fullmatch(r"C\d+", code):
        raise ToolInputError(f"{code!r} is not an LCSC number.", remedy="LCSC numbers are C followed by digits, e.g. C6186.")
    data = _get(API.format(code=code))
    result = data.get("result") if isinstance(data, dict) else None
    if not data.get("success") or not result or not result.get("dataStr"):
        raise ToolInputError(f"EasyEDA has no symbol and footprint for {code}.",
                             remedy="Some LCSC parts have no EasyEDA model; draw it with create_library_symbol / "
                                    "create_library_footprint, or pick another part.")
    return result


def _f(v, default: float = 0.0) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _clean(name: str) -> str:
    name = re.sub(r"[\\/:\"*?<>|\s]+", "_", str(name)).strip("_.")
    return name or "part"


# --- geometry helpers --------------------------------------------------------------


def _svg_tokens(path: str) -> list:
    return re.findall(r"[MmLlHhVvAaCcQqZz]|-?\d*\.?\d+(?:[eE][-+]?\d+)?", path)


def _arc_center(x1, y1, rx, ry, phi, large, sweep, x2, y2):
    """SVG endpoint arc to (cx, cy, r, start angle, delta angle), circles only (rx == ry)."""
    r = (abs(rx) + abs(ry)) / 2 or 1e-9
    dx, dy = (x2 - x1) / 2, (y2 - y1) / 2
    d = math.hypot(dx, dy)
    if d < 1e-12:
        return None
    r = max(r, d)
    h = math.sqrt(max(r * r - d * d, 0.0))
    mx, my = (x1 + x2) / 2, (y1 + y2) / 2
    ux, uy = -dy / d, dx / d
    sign = 1 if large != sweep else -1
    cx, cy = mx + sign * h * ux, my + sign * h * uy
    a1 = math.atan2(y1 - cy, x1 - cx)
    a2 = math.atan2(y2 - cy, x2 - cx)
    delta = a2 - a1
    if sweep and delta < 0:
        delta += 2 * math.pi
    elif not sweep and delta > 0:
        delta -= 2 * math.pi
    return cx, cy, r, a1, delta


def _path_pieces(path: str) -> list:
    """An SVG path as pieces: ("poly", [(x, y)...], closed) and ("arc", start, mid, end)."""
    toks = _svg_tokens(path)
    pieces, pts = [], []
    cur = start = (0.0, 0.0)
    cmd, i = None, 0

    def flush(closed=False):
        nonlocal pts
        if len(pts) > 1:
            pieces.append(("poly", pts, closed))
        pts = []
    while i < len(toks):
        t = toks[i]
        if re.fullmatch(r"[A-Za-z]", t):
            cmd = t
            i += 1
            if cmd in "Zz":
                if pts:
                    pts.append(start)
                    flush(True)
                cur = start
                continue
        if cmd is None:
            i += 1
            continue
        rel = cmd.islower()
        c = cmd.upper()
        try:
            if c == "M":
                x, y = float(toks[i]), float(toks[i + 1])
                i += 2
                if rel:
                    x, y = cur[0] + x, cur[1] + y
                flush()
                cur = start = (x, y)
                pts = [cur]
                cmd = "l" if rel else "L"
            elif c == "L":
                x, y = float(toks[i]), float(toks[i + 1])
                i += 2
                cur = (cur[0] + x, cur[1] + y) if rel else (x, y)
                pts = pts or [cur]
                pts.append(cur)
            elif c in "HV":
                v = float(toks[i])
                i += 1
                if c == "H":
                    cur = (cur[0] + v if rel else v, cur[1])
                else:
                    cur = (cur[0], cur[1] + v if rel else v)
                pts.append(cur)
            elif c == "A":
                rx, ry, phi, large, sweep, x, y = (float(toks[i + k]) for k in range(7))
                i += 7
                end = (cur[0] + x, cur[1] + y) if rel else (x, y)
                arc = _arc_center(cur[0], cur[1], rx, ry, phi, int(large), int(sweep), end[0], end[1])
                if arc:
                    flush()
                    cx, cy, r, a1, delta = arc
                    mid = (cx + r * math.cos(a1 + delta / 2), cy + r * math.sin(a1 + delta / 2))
                    pieces.append(("arc", cur, mid, end))
                cur = end
                pts = [cur]
            elif c in "CQ":
                n = 6 if c == "C" else 4
                vals = [float(toks[i + k]) for k in range(n)]
                i += n
                if rel:
                    vals = [v + (cur[k % 2]) for k, v in enumerate(vals)]
                ctrl = [cur] + [(vals[k], vals[k + 1]) for k in range(0, n, 2)]
                pts = pts or [cur]
                for s in range(1, 9):
                    tt = s / 8
                    pts.append(_bezier(ctrl, tt))
                cur = ctrl[-1]
            else:
                i += 1
        except (IndexError, ValueError):
            break
    flush()
    return pieces


def _bezier(ctrl, t):
    pts = list(ctrl)
    while len(pts) > 1:
        pts = [((1 - t) * a[0] + t * b[0], (1 - t) * a[1] + t * b[1]) for a, b in zip(pts, pts[1:])]
    return pts[0]


def _numbers(text: str) -> list[float]:
    return [float(v) for v in re.findall(r"-?\d*\.?\d+(?:[eE][-+]?\d+)?", text or "")]


def _pairs(text: str) -> list[tuple[float, float]]:
    n = _numbers(text)
    return [(n[k], n[k + 1]) for k in range(0, len(n) - 1, 2)]


# --- symbol ----------------------------------------------------------------------------


def _stroke(width=0.254):
    return [Sym("stroke"), make("width", width), make("type", Sym("default"))]


def _fill(filled: bool):
    return [Sym("fill"), make("type", Sym("outline" if filled else "none"))]


def _filled(color: str) -> bool:
    return bool(color) and color.lower() not in ("none", "")


def _symbol_unit(shapes: list[str], ox: float, oy: float) -> tuple[list, list, tuple]:
    """Graphics and pins of one unit, in KiCad symbol coordinates (mm, y up)."""
    def sx(x):
        return round((_f(x) - ox) * U, 4)

    def sy(y):
        return round(-(_f(y) - oy) * U, 4)
    graphics, pins = [], []
    xs, ys = [], []
    for raw in shapes:
        f = raw.split("~")
        kind = f[0]
        if kind == "R" and len(f) > 6:
            x, y, w, h = _f(f[1]), _f(f[2]), _f(f[5]), _f(f[6])
            graphics.append([Sym("rectangle"), make("start", sx(x), sy(y)), make("end", sx(x + w), sy(y + h)),
                             _stroke(), [Sym("fill"), make("type", Sym("background"))]])
            xs += [sx(x), sx(x + w)]
            ys += [sy(y), sy(y + h)]
        elif kind == "E" and len(f) > 4:
            cx, cy, rx = _f(f[1]), _f(f[2]), _f(f[3])
            fill = _filled(f[8]) if len(f) > 8 else False
            graphics.append([Sym("circle"), make("center", sx(cx), sy(cy)), make("radius", round(rx * U, 4)),
                             _stroke(), _fill(fill)])
        elif kind in ("PL", "PG") and len(f) > 1:
            pts = _pairs(f[1])
            if kind == "PG" and pts:
                pts.append(pts[0])
            fill = kind == "PG" and len(f) > 5 and _filled(f[5])
            if len(pts) > 1:
                graphics.append([Sym("polyline"), [Sym("pts"), *[make("xy", sx(x), sy(y)) for x, y in pts]],
                                 _stroke(), _fill(fill)])
        elif kind in ("PT", "A") and len(f) > 1:
            fill = len(f) > 5 and _filled(f[5]) if kind == "PT" else False
            for piece in _path_pieces(f[1]):
                if piece[0] == "poly":
                    graphics.append([Sym("polyline"), [Sym("pts"), *[make("xy", sx(x), sy(y)) for x, y in piece[1]]],
                                     _stroke(), _fill(fill and piece[2])])
                else:
                    _, a, m, b = piece
                    graphics.append([Sym("arc"), make("start", sx(a[0]), sy(a[1])), make("mid", sx(m[0]), sy(m[1])),
                                     make("end", sx(b[0]), sy(b[1])), _stroke(), _fill(False)])
        elif kind == "P":
            pin = _pin(raw, sx, sy)
            if pin:
                pins.append(pin)
    return graphics, pins, (xs, ys)


def _pin(raw: str, sx, sy) -> dict | None:
    segs = raw.split("^^")
    head = segs[0].split("~")
    if len(head) < 6:
        return None
    x, y = _f(head[4]), _f(head[5])
    etype = PIN_TYPES.get(head[2], "passive")
    length, angle = 2.54, 0
    if len(segs) > 2:
        path = segs[2].split("~")[0]
        m = re.search(r"([hHvV])\s*(-?\d*\.?\d+)", path)
        if m:
            d = float(m.group(2))
            length = round(abs(d) * U, 4)
            if m.group(1) in "hH":
                angle = 0 if d > 0 else 180
            else:
                angle = 270 if d > 0 else 90  # screen y down -> symbol y up
        else:
            pts = _pairs(path)
            if len(pts) >= 2:
                (x0, y0), (x1, y1) = pts[0], pts[-1]
                length = round(math.hypot(x1 - x0, y1 - y0) * U, 4)
                angle = 0 if x1 > x0 else 180 if x1 < x0 else (270 if y1 > y0 else 90)
    name, name_shown = "", True
    if len(segs) > 3:
        nf = segs[3].split("~")
        name = nf[4] if len(nf) > 4 else ""
        name_shown = nf[0] == "1"
    number, number_shown = head[3], True
    if len(segs) > 4:
        nf = segs[4].split("~")
        if len(nf) > 4 and nf[4]:
            number = nf[4]
        number_shown = nf[0] == "1"
    inverted = len(segs) > 5 and segs[5].split("~")[0] == "1"
    clock = len(segs) > 6 and segs[6].split("~")[0] == "1"
    shape = "inverted_clock" if inverted and clock else "inverted" if inverted else "clock" if clock else "line"
    return {"x": sx(x), "y": sy(y), "angle": angle, "length": max(length, 0.0), "type": etype,
            "name": name or "~", "number": str(number), "shape": shape,
            "name_shown": name_shown, "number_shown": number_shown}


def build_symbol(part: dict, name: str, footprint: str, fields: dict) -> list:
    head = part["dataStr"]["head"]
    units_src = [sp["dataStr"] for sp in part.get("subparts") or []] or [part["dataStr"]]
    units = []
    for ds in units_src:
        h = ds["head"]
        units.append(_symbol_unit(ds["shape"], _f(h.get("x")), _f(h.get("y"))))
    # Pins onto KiCad's 1.27 mm grid: shift every unit by the first pin's offset.
    first = next((p for _, pins, _ in units for p in pins), None)
    dx = dy = 0.0
    if first:
        dx = round(round(first["x"] / GRID) * GRID - first["x"], 4)
        dy = round(round(first["y"] / GRID) * GRID - first["y"], 4)

    def move(node):
        if isinstance(node, list):
            if node and node[0] in (Sym("xy"), Sym("start"), Sym("end"), Sym("mid"), Sym("center")):
                return [node[0], round(node[1] + dx, 4), round(node[2] + dy, 4)]
            return [move(n) for n in node]
        return node
    all_pins = [p for _, pins, _ in units for p in pins]
    hide_names = all_pins and not any(p["name_shown"] for p in all_pins)
    hide_numbers = all_pins and not any(p["number_shown"] for p in all_pins)
    ys = [p["y"] + dy for p in all_pins]
    xs = [p["x"] + dx for p in all_pins]
    for graphics, _, _ in units:
        for gx, gy in _points(graphics):
            xs.append(gx + dx)
            ys.append(gy + dy)
    top = max(ys, default=2.54) + 1.27
    bottom = min(ys, default=-2.54) - 1.27
    left = min(xs, default=0)

    def prop(key, value, x=0.0, y=0.0, hide=True):
        node = [Sym("property"), key, str(value), make("at", round(x, 4), round(y, 4), 0),
                [Sym("effects"), make("font", make("size", 1.27, 1.27)), *( [make("justify", Sym("left"))] if not hide else []),
                 *([make("hide", Sym("yes"))] if hide else [])]]
        return node
    reference = re.sub(r"[^A-Za-z#]", "", str(head.get("c_para", {}).get("pre", "U"))) or "U"
    props = [prop("Reference", reference, left, top, hide=False), prop("Value", name, left, bottom, hide=False),
             prop("Footprint", footprint), prop("Datasheet", fields.get("Datasheet", "")),
             prop("Description", fields.get("Description", ""))]
    for key, value in fields.items():
        if key not in ("Datasheet", "Description") and value:
            props.append(prop(key, value))
    node = [Sym("symbol"), name]
    if hide_numbers:
        node.append([Sym("pin_numbers"), make("hide", Sym("yes"))])
    pn = [Sym("pin_names"), make("offset", 0.254)]
    if hide_names:
        pn.append(make("hide", Sym("yes")))
    node.append(pn)
    node += [make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")), make("on_board", Sym("yes")), *props]
    for n, (graphics, pins, _) in enumerate(units, start=1):
        node.append([Sym("symbol"), f"{name}_{n}_1", *move(graphics), *[_pin_node(p, dx, dy) for p in pins]])
    node.append(make("embedded_fonts", Sym("no")))
    return node


def _points(nodes) -> list[tuple[float, float]]:
    """Every point a symbol drawing touches (circles by their extremes)."""
    out = []
    for node in nodes:
        if not isinstance(node, list) or not node:
            continue
        if node[0] in (Sym("xy"), Sym("start"), Sym("end"), Sym("mid")) and len(node) >= 3:
            out.append((float(node[1]), float(node[2])))
        elif node[0] == Sym("circle"):
            c = sexpr.child(node, "center")
            r = float(sexpr.value(node, "radius", 0))
            if c:
                out += [(c[1] - r, c[2] - r), (c[1] + r, c[2] + r)]
        else:
            out += _points(node[1:])
    return out


def _pin_node(p: dict, dx: float, dy: float) -> list:
    font = make("effects", make("font", make("size", 1.0, 1.0)))
    return [Sym("pin"), Sym(p["type"]), Sym(p["shape"]), make("at", round(p["x"] + dx, 4), round(p["y"] + dy, 4), p["angle"]),
            make("length", p["length"]), [Sym("name"), p["name"], font], [Sym("number"), p["number"], font]]


# --- footprint --------------------------------------------------------------------------


def _fmt(v: float) -> str:
    s = f"{v:.4f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def build_footprint(part: dict, name: str, model_path: str | None, model_info: dict | None) -> tuple[str, dict]:
    pkg = part["packageDetail"]["dataStr"]
    head = pkg["head"]
    ox, oy = _f(head.get("x")), _f(head.get("y"))

    def px(x):
        return (_f(x) - ox) * U

    def py(y):
        return (_f(y) - oy) * U
    lines, pads = [], []
    box = [math.inf, math.inf, -math.inf, -math.inf]
    tht = False

    def grow(x, y):
        box[0], box[1], box[2], box[3] = min(box[0], x), min(box[1], y), max(box[2], x), max(box[3], y)
    for raw in pkg["shape"]:
        f = raw.split("~")
        kind = f[0]
        if kind == "PAD" and len(f) > 11:
            pad, through = _pad(f, px, py, grow)
            tht |= through
            pads.append(pad)
        elif kind == "TRACK" and len(f) > 4:
            layer = FP_LAYERS.get(f[2])
            if not layer:
                continue
            w = max(_f(f[1]) * U, 0.05)
            pts = _pairs(f[4])
            for (x1, y1), (x2, y2) in zip(pts, pts[1:]):
                lines.append(f'\t(fp_line (start {_fmt(px(x1))} {_fmt(py(y1))}) (end {_fmt(px(x2))} {_fmt(py(y2))}) '
                             f'(stroke (width {_fmt(w)}) (type solid)) (layer "{layer}"))')
                if layer in ("F.Fab", "F.SilkS"):
                    grow(px(x1), py(y1))
                    grow(px(x2), py(y2))
        elif kind == "CIRCLE" and len(f) > 5:
            layer = FP_LAYERS.get(f[5])
            if not layer:
                continue
            cx, cy, r, w = px(f[1]), py(f[2]), _f(f[3]) * U, max(_f(f[4]) * U, 0.05)
            fill = " (fill yes)" if r < 0.2 else ""
            lines.append(f'\t(fp_circle (center {_fmt(cx)} {_fmt(cy)}) (end {_fmt(cx + max(r, 0.05))} {_fmt(cy)}) '
                         f'(stroke (width {_fmt(w)}) (type solid)){fill} (layer "{layer}"))')
        elif kind == "ARC" and len(f) > 4:
            layer = FP_LAYERS.get(f[2])
            if not layer:
                continue
            w = max(_f(f[1]) * U, 0.05)
            for piece in _path_pieces(f[4]):
                if piece[0] == "arc":
                    _, a, m, b = piece
                    lines.append(f'\t(fp_arc (start {_fmt(px(a[0]))} {_fmt(py(a[1]))}) (mid {_fmt(px(m[0]))} {_fmt(py(m[1]))}) '
                                 f'(end {_fmt(px(b[0]))} {_fmt(py(b[1]))}) (stroke (width {_fmt(w)}) (type solid)) (layer "{layer}"))')
        elif kind == "RECT" and len(f) > 5:
            layer = FP_LAYERS.get(f[5])
            if not layer:
                continue
            x, y, w, h = px(f[1]), py(f[2]), _f(f[3]) * U, _f(f[4]) * U
            sw = max(_f(f[8]) * U, 0.05) if len(f) > 8 and f[8] else 0.1
            lines.append(f'\t(fp_rect (start {_fmt(x)} {_fmt(y)}) (end {_fmt(x + w)} {_fmt(y + h)}) '
                         f'(stroke (width {_fmt(sw)}) (type solid)) (layer "{layer}"))')
        elif kind == "HOLE" and len(f) > 3:
            d = _f(f[3]) * 2 * U
            x, y = px(f[1]), py(f[2])
            pads.append(f'\t(pad "" np_thru_hole circle (at {_fmt(x)} {_fmt(y)}) (size {_fmt(d)} {_fmt(d)}) '
                        f'(drill {_fmt(d)}) (layers "*.Cu" "*.Mask"))')
            grow(x - d / 2, y - d / 2)
            grow(x + d / 2, y + d / 2)
            tht = True
        elif kind == "SOLIDREGION" and len(f) > 4:
            layer_id, kind_ = f[1], (f[4] if len(f) > 4 else "solid")
            if layer_id == "100" or kind_ == "cutout":
                continue
            layer = "Edge.Cuts" if kind_ == "npth" else FP_LAYERS.get(layer_id)
            if not layer:
                continue
            for piece in _path_pieces(f[3]):
                if piece[0] != "poly" or len(piece[1]) < 3:
                    continue
                pts = " ".join(f"(xy {_fmt(px(x))} {_fmt(py(y))})" for x, y in piece[1])
                filled = "yes" if layer not in ("F.Fab", "Edge.Cuts") else "no"
                lines.append(f'\t(fp_poly (pts {pts}) (stroke (width 0.1) (type solid)) (fill {filled}) (layer "{layer}"))')
                if layer == "F.Fab":
                    for x, y in piece[1]:
                        grow(px(x), py(y))
    if box[0] == math.inf:
        box = [-1, -1, 1, 1]
    c = [round(math.floor((box[0] - 0.25) / 0.05) * 0.05, 2), round(math.floor((box[1] - 0.25) / 0.05) * 0.05, 2),
         round(math.ceil((box[2] + 0.25) / 0.05) * 0.05, 2), round(math.ceil((box[3] + 0.25) / 0.05) * 0.05, 2)]
    lines.append(f'\t(fp_rect (start {_fmt(c[0])} {_fmt(c[1])}) (end {_fmt(c[2])} {_fmt(c[3])}) '
                 '(stroke (width 0.05) (type solid)) (layer "F.CrtYd"))')
    desc = f"{part.get('title', '')} {head.get('c_para', {}).get('package', '')}. Source: {SOURCE}"
    attr = "through_hole" if tht else "smd"
    text = [f'(footprint "{name}"', '\t(version 20241229)', '\t(generator "kicad_mcp")', '\t(generator_version "10.0")',
            '\t(layer "F.Cu")', f'\t(descr {json.dumps(desc, ensure_ascii=False)})',
            f'\t(tags {json.dumps("LCSC " + str(part.get("lcsc", {}).get("number", "")), ensure_ascii=False)})',
            f'\t(property "Reference" "REF**" (at 0 {_fmt(c[1] - 1)} 0) (layer "F.SilkS") '
            '(effects (font (size 1 1) (thickness 0.15))))',
            f'\t(property "Value" {json.dumps(name)} (at 0 {_fmt(c[3] + 1)} 0) (layer "F.Fab") '
            '(effects (font (size 1 1) (thickness 0.15))))',
            '\t(property "Datasheet" "" (at 0 0 0) (layer "F.Fab") (hide yes) (effects (font (size 1 1))))',
            f'\t(property "Description" {json.dumps(desc, ensure_ascii=False)} (at 0 0 0) (layer "F.Fab") (hide yes) '
            '(effects (font (size 1 1))))',
            f'\t(attr {attr})',
            '\t(fp_text user "${REFERENCE}" (at 0 0 0) (layer "F.Fab") (effects (font (size 0.5 0.5) (thickness 0.08))))',
            *lines, *pads]
    if model_path and model_info:
        o, r = model_info["offset"], model_info["rotation"]
        text.append(f'\t(model {json.dumps(model_path)} (offset (xyz {_fmt(o[0])} {_fmt(o[1])} {_fmt(o[2])})) '
                    f'(scale (xyz 1 1 1)) (rotate (xyz {_fmt(r[0])} {_fmt(r[1])} {_fmt(r[2])})))')
    text.append('\t(embedded_fonts no)')
    text.append(')')
    stats = {"pads": len(pads), "through_hole": tht, "courtyard_mm": [round(c[2] - c[0], 2), round(c[3] - c[1], 2)]}
    return "\n".join(text) + "\n", stats


def _pad(f: list[str], px, py, grow) -> tuple[str, bool]:
    shape = f[1]
    cx, cy = px(f[2]), py(f[3])
    w, h = _f(f[4]) * U, _f(f[5]) * U
    layer = f[6]
    number = f[8]
    hole_r = _f(f[9]) * U
    rot = _f(f[11]) % 360
    hole_len = _f(f[13]) * U if len(f) > 13 else 0.0
    through = hole_r > 0 or layer == "11"
    plated = not (len(f) > 15 and f[15] == "N")
    if through:
        kind = "thru_hole" if plated else "np_thru_hole"
        layers = '"*.Cu" "*.Mask"'
    elif layer == "2":
        kind, layers = "smd", '"B.Cu" "B.Paste" "B.Mask"'
    else:
        kind, layers = "smd", '"F.Cu" "F.Paste" "F.Mask"'
    drill = ""
    if through:
        d = hole_r * 2
        if hole_len > d + 1e-6:
            # The slot runs along the pad's long side, in the pad's own frame.
            pts = _pairs(f[14]) if len(f) > 14 else []
            along_y = len(pts) >= 2 and abs(pts[1][1] - pts[0][1]) > abs(pts[1][0] - pts[0][0])
            if rot in (90, 270):
                along_y = not along_y
            dx_, dy_ = (d, hole_len) if along_y else (hole_len, d)
            drill = f" (drill oval {_fmt(dx_)} {_fmt(dy_)})"
        else:
            drill = f" (drill {_fmt(max(d, 0.1))})"
    extent = max(w, h) / 2
    grow(cx - extent, cy - extent)
    grow(cx + extent, cy + extent)
    num = json.dumps(number)
    if shape == "POLYGON":
        pts = _pairs(f[10])
        rel = []
        for x, y in pts:
            p = (round(px(x) - cx, 4), round(py(y) - cy, 4))
            if not rel or p != rel[-1]:
                rel.append(p)
        if len(rel) > 1 and rel[0] == rel[-1]:
            rel.pop()
        size = max(min(w, h) * 0.5, 0.05)
        poly = " ".join(f"(xy {_fmt(x)} {_fmt(y)})" for x, y in rel)
        return (f'\t(pad {num} {kind} custom (at {_fmt(cx)} {_fmt(cy)}) (size {_fmt(size)} {_fmt(size)}){drill} '
                f'(layers {layers}) (options (clearance outline) (anchor circle)) '
                f'(primitives (gr_poly (pts {poly}) (width 0) (fill yes))))'), through
    ki_shape = {"RECT": "rect", "ELLIPSE": "circle", "OVAL": "oval"}.get(shape, "rect")
    if ki_shape == "circle" and abs(w - h) > 1e-6:
        ki_shape = "oval"
    angle = f" {_fmt(-rot if rot else 0)}" if rot else ""
    # EasyEDA turns clockwise on screen, KiCad's footprint angle counter-clockwise.
    return (f'\t(pad {num} {kind} {ki_shape} (at {_fmt(cx)} {_fmt(cy)}{angle}) (size {_fmt(w)} {_fmt(h)}){drill} '
            f'(layers {layers}))'), through


# --- 3D ------------------------------------------------------------------------------------


def model_node(part: dict) -> dict | None:
    pkg = part["packageDetail"]["dataStr"]
    for raw in pkg["shape"]:
        if not raw.startswith("SVGNODE~"):
            continue
        try:
            node = json.loads(raw.split("~", 1)[1])
        except ValueError:
            continue
        attrs = dict(node.get("attrs") or {})
        if attrs.get("c_etype") == "outline3D" and attrs.get("uuid"):
            # The drawn outline's centre is where the body goes; c_origin is sometimes
            # a stale corner instead (SOT-223 C6186, for one).
            pts = []
            for child in node.get("childNodes") or []:
                ca = child.get("attrs") or {}
                pts += _pairs(ca.get("points") or ca.get("d") or "")
            if pts:
                xs, ys = [q[0] for q in pts], [q[1] for q in pts]
                attrs["outline_centre"] = ((min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2)
            return attrs
    return None


def _obj_extent(obj: str) -> tuple[list[float], list[float]]:
    vs = [[float(v) for v in line.split()[1:4]] for line in obj.splitlines() if line.startswith("v ")]
    if not vs:
        return [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]
    lo = [min(v[i] for v in vs) for i in range(3)]
    hi = [max(v[i] for v in vs) for i in range(3)]
    return lo, hi


def placement(part: dict, attrs: dict, obj_text: str | None) -> dict:
    head = part["packageDetail"]["dataStr"]["head"]
    ox, oy = _f(head.get("x")), _f(head.get("y"))
    cx, cy = attrs.get("outline_centre") or tuple(_f(v) for v in (attrs.get("c_origin", "0,0").split(",") + ["0"])[:2])
    rot = [_f(v) for v in (attrs.get("c_rotation", "0,0,0").split(",") + ["0", "0"])[:3]]
    z_attr = _f(attrs.get("z")) * U
    lo, hi = _obj_extent(obj_text) if obj_text else ([0, 0, 0], [0, 0, 0])
    # Height of the model's underside after its x/y turns (multiples of 90 degrees).
    rx, ry = round(rot[0]) % 360, round(rot[1]) % 360
    bottom = lo[2]
    if rx in (90, 270):
        bottom = -hi[1] if rx == 90 else lo[1]
    elif ry in (90, 270):
        bottom = lo[0] if ry == 90 else -hi[0]
    elif rx == 180 or ry == 180:
        bottom = -hi[2]
    centre = [(lo[0] + hi[0]) / 2, (lo[1] + hi[1]) / 2]
    a = math.radians(-rot[2])
    rcx = centre[0] * math.cos(a) - centre[1] * math.sin(a)
    rcy = centre[0] * math.sin(a) + centre[1] * math.cos(a)
    offset = [round((cx - ox) * U - rcx, 4), round(-(cy - oy) * U - rcy, 4), round(-bottom + z_attr, 4)]
    rotation = [round((360 - r) % 360, 3) for r in rot]
    return {"offset": offset, "rotation": rotation, "name": attrs.get("title", "")}


# --- libraries ---------------------------------------------------------------------------


def _table_entry(folder: Path, install, table_name: str, nickname: str, uri: str) -> bool:
    path = folder / table_name
    text = _read(path)
    own = {str(sexpr.value(n, "name")) for n in sexpr.children(_parse(text, path), "lib")} if text else set()
    if nickname in own:
        return False
    taken = {n.lower(): e for n, e in resolve_tables(install, None, table_name).items()}
    if nickname.lower() in taken:
        raise ToolInputError(f"{nickname} is a global library; a project library of that name would hide it.",
                             remedy="Pass library= another nickname, e.g. LCSC_parts.")
    entry = [make("name", nickname), make("type", "KiCad"), make("uri", uri), make("options", ""),
             make("descr", "Parts imported from LCSC; source: " + SOURCE)]
    if table_name == "sym-lib-table":
        new = _with_entry(text, entry)
    elif text is None:
        new = f'(fp_lib_table\n\t(version 7)\n\t(lib {" ".join(_inline(x) for x in entry)})\n)\n'
    else:
        newline = "\r\n" if "\r\n" in text else "\n"
        new = _before_close(text, f'\t(lib {" ".join(_inline(x) for x in entry)}){newline}')
    path.write_bytes(new.encode("utf-8"))
    return True


def import_part(install, project: str | Path, code: str, library: str = "LCSC", model: bool = True,
                overwrite: bool = False, part: dict | None = None, details: dict | None = None) -> dict:
    folder = hierarchy.find_project_dir(project)
    if folder is None:
        raise ToolInputError(f"No KiCad project (.kicad_pro) in {Path(project)} or the folders above it.",
                             remedy="Pass the project folder, or a schematic or board in it.")
    library = _usable(library, "Library nickname")
    part = part or fetch(code)
    code = str((part.get("lcsc") or {}).get("number") or code).upper()
    c_para = part["dataStr"]["head"].get("c_para", {})
    pkg_para = part["packageDetail"]["dataStr"]["head"].get("c_para", {})
    sym_name = _clean(part.get("title") or c_para.get("name") or code)
    fp_name = _clean(pkg_para.get("package") or c_para.get("package") or f"{sym_name}_FP")
    sym_file = folder / f"{library}.kicad_sym"
    fp_dir = folder / f"{library}.pretty"
    shapes_dir = folder / f"{library}.3dshapes"
    fp_id = f"{library}:{fp_name}"

    if details is None:
        try:
            from . import parts  # noqa: PLC0415
            details = parts.lcsc_part(code)
        except Exception:  # noqa: BLE001 - extra details only
            details = {}
    fields = {
        "Datasheet": details.get("datasheet") or "",
        "Description": (details.get("description") or part.get("description") or sym_name) + f". Source: {SOURCE}",
        "LCSC": code,
        "MPN": c_para.get("Manufacturer Part") or details.get("mpn") or sym_name,
        "Manufacturer": c_para.get("Manufacturer") or details.get("manufacturer") or "",
        "JLCPCB Part Class": c_para.get("JLCPCB Part Class", ""),
        "Source": SOURCE,
    }

    out = {"lcsc": code, "symbol": f"{library}:{sym_name}", "footprint": fp_id, "library": library,
           "symbol_library": str(sym_file), "footprint_file": str(fp_dir / f"{fp_name}.kicad_mod"),
           "source": SOURCE}

    # Footprint and 3D first: the symbol names the footprint.
    fp_file = fp_dir / f"{fp_name}.kicad_mod"
    model_rel = None
    model_info = None
    if model:
        attrs = model_node(part)
        if attrs:
            stem = _clean(attrs.get("title") or fp_name)
            step_file = shapes_dir / f"{stem}.step"
            obj_text = None
            try:
                obj_text = _get(OBJ_URL.format(uuid=attrs["uuid"]), binary=True).decode("utf-8", errors="replace")
                if overwrite or not step_file.exists():
                    step = _get(STEP_URL.format(uuid=attrs["uuid"]), binary=True, timeout=60)
                    if step[:20].lstrip().startswith(b"ISO-10303"):
                        shapes_dir.mkdir(parents=True, exist_ok=True)
                        step_file.write_bytes(step)
                if step_file.exists():
                    model_info = placement(part, attrs, obj_text)
                    model_rel = f"${{KIPRJMOD}}/{library}.3dshapes/{step_file.name}"
                    out["model"] = str(step_file)
            except ToolInputError as exc:
                out["model_error"] = exc.message
        else:
            out["model_error"] = "EasyEDA has no 3D model for this footprint."
    if fp_file.exists() and not overwrite:
        out["footprint_existed"] = True
    else:
        text, stats = build_footprint(part, fp_name, model_rel, model_info)
        fp_dir.mkdir(parents=True, exist_ok=True)
        fp_file.write_text(text, encoding="utf-8")
        out.update(stats)

    node = build_symbol(part, sym_name, fp_id, fields)
    # the project's symbol library and tables: another import or edit may write them too
    with EDIT_LOCK:
        text = _read(sym_file)
        if text is not None:
            tree = _parse(text, sym_file)
            existing = [n for n in sexpr.children(tree, "symbol") if len(n) > 1 and str(n[1]) == sym_name]
            if existing and not overwrite:
                out["symbol_existed"] = True
            else:
                if existing:
                    tree = [n for n in tree if not (isinstance(n, list) and n and n[0] == Sym("symbol")
                                                    and len(n) > 1 and str(n[1]) == sym_name)]
                    text = sexpr.dumps(tree)
                sym_file.write_bytes(_with_symbol(text, node).encode("utf-8"))
        else:
            sym_file.write_bytes(_with_symbol(None, node).encode("utf-8"))
        out["pins"] = sum(1 for n in sexpr.find_all(node, "pin"))
        out["registered"] = {
            "sym-lib-table": _table_entry(folder, install, "sym-lib-table", library, f"${{KIPRJMOD}}/{library}.kicad_sym"),
            "fp-lib-table": _table_entry(folder, install, "fp-lib-table", library, f"${{KIPRJMOD}}/{library}.pretty"),
        }
    out["fields"] = {k: v for k, v in fields.items() if v}
    out["reference_prefix"] = re.sub(r"[^A-Za-z]", "", str(c_para.get("pre", "U"))) or "U"
    return out
