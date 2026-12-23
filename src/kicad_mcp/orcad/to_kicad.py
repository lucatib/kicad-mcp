"""Write an OrCAD Capture design (orcad.dsn.Design) as a KiCad project.

Each Capture page becomes a sheet under a root sheet that holds one sheet
symbol per page. Symbols go into a project library <name>.kicad_sym (one unit
per package device; pins every device shares, such as supplies, go in the
common unit). Globals become power symbols drawn like the Capture ones; ports
and off-page connectors become global labels; net aliases become labels --
global when the name is used on another page too, as Capture's aliases connect
across the pages of a schematic folder. A hierarchical block becomes a sheet
symbol on its page: the ports of the schematic it stands for are hierarchical
labels there, and that schematic's names stay local. Junctions are recomputed where a wire
end or a connected pin meets the middle of a wire.

Coordinates: Capture's 1/100 inch with y down; KiCad schematics in mm with y
down, symbol libraries with y up.
"""

from __future__ import annotations

import math
import re
import uuid as _uuid
from collections import defaultdict
from pathlib import Path

from .. import sexpr
from ..sexpr import Sym, make
from . import dsn

U = 0.254
FONT = 1.27
IGNORED_PROPS = {"PCB Footprint", "COMPKEY", "COMPLOCKED", "COMPFIXED", "COMPGROUP", "COMPROT", "COMPLOC",
                 "COMPSIDE", "COMPHEIGHT", "FPLIST", "DECOUPLER", "MEMORY", "Part Reference", "Value",
                 "Reference", "Name", "Source Package", "Source Library", "Implementation",
                 "Implementation Path", "Implementation Type", "Graphic", "Primitive", "Part Number"}
ETYPES = {"input": "input", "output": "output", "bidirectional": "bidirectional",
          "open_collector": "open_collector", "passive": "passive", "tri_state": "tri_state",
          "open_emitter": "open_emitter", "power_in": "power_in"}
ROT = {0: (1, 0, 0, 1), 1: (0, 1, -1, 0), 2: (-1, 0, 0, -1), 3: (0, -1, 1, 0)}


FIELDS = {"Reference", "Value", "Footprint", "Datasheet"}      # every KiCad symbol has these; written once
GRID = 10       # Capture units between two pins
MARGIN = 50     # Capture units around the page, so the drawing clears KiCad's frame
FIELD_FONT = 1.016


def mm(v: float) -> float:
    return round(v * U, 4)


def pm(v: float) -> float:
    """A page coordinate: Capture units to mm, inside the margin."""
    return round((v + MARGIN) * U, 4)


def orc(code: int, x: float, y: float) -> tuple[float, float]:
    """Capture's instance transform (library frame to page frame, both y down)."""
    if code & 4:
        x = -x
    a, b, c, d = ROT[code & 3]
    return a * x + b * y, c * x + d * y


def _kicad_canvas(angle: int, mirror: str | None, x: float, y_up: float) -> tuple[float, float]:
    a = math.radians(angle)
    px = x * math.cos(a) - y_up * math.sin(a)
    py = x * math.sin(a) + y_up * math.cos(a)
    dx, dy = px, -py
    if mirror == "x":
        dy = -dy
    elif mirror == "y":
        dx = -dx
    return round(dx, 6), round(dy, 6)


def _placement_table() -> dict[int, tuple[int, str | None]]:
    """For each Capture orientation code, the KiCad (angle, mirror) drawing the same."""
    table = {}
    probes = [(1, 0), (0, 1), (2, 3)]
    for code in range(8):
        for angle in (0, 90, 180, 270):
            for mirror in (None, "y", "x"):
                if all(_kicad_canvas(angle, mirror, x, -y) == tuple(float(v) for v in orc(code, x, y))
                       for x, y in probes):
                    table.setdefault(code, (angle, mirror))
    return table


PLACEMENT = _placement_table()


def uid(*parts: object) -> str:
    return str(_uuid.uuid5(_uuid.NAMESPACE_URL, "kicad-mcp/orcad/" + "/".join(str(p) for p in parts)))


def _font(size: float = FONT, hide: bool = False, justify: list[str] | None = None) -> sexpr.SExpr:
    eff = make("effects", make("font", make("size", size, size)))
    if justify:
        eff.append([Sym("justify")] + [Sym(j) for j in justify])
    if hide:
        eff.append(make("hide", Sym("yes")))
    return eff


def _stroke(width: float = 0) -> sexpr.SExpr:
    return make("stroke", make("width", width), make("type", Sym("default")))


def _fill(kind: str = "none") -> sexpr.SExpr:
    return make("fill", make("type", Sym(kind)))


def pin_name(name: str) -> str:
    """Capture marks an overbar with a backslash after each letter under it:
    PB2/D2/C\\S\\2\\ is PB2/D2/~{CS2} in KiCad."""
    if "\\" not in name:
        return name
    out, bar = [], []
    i = 0
    while i < len(name):
        c = name[i]
        if c == "\\":
            i += 1
            continue
        over = i + 1 < len(name) and name[i + 1] == "\\"
        if over:
            bar.append(c)
        else:
            if bar:
                out.append("~{" + "".join(bar) + "}")
                bar = []
            out.append(c)
        i += 1
    if bar:
        out.append("~{" + "".join(bar) + "}")
    return "".join(out)


def safe_name(name: str) -> str:
    for suffix in (".Normal", ".Convert"):
        if name.endswith(suffix):
            name = name[: -len(suffix)]
    return re.sub(r'[:/\\"]', "_", name).strip() or "PART"


# --- graphics -------------------------------------------------------------------------


def _pts(points) -> sexpr.SExpr:
    return [Sym("pts")] + [make("xy", round(x, 4), round(y, 4)) for x, y in points]


def _ellipse_points(cx, cy, rx, ry, a0=0.0, a1=2 * math.pi, n=32):
    return [(cx + rx * math.cos(a0 + (a1 - a0) * k / n), cy + ry * math.sin(a0 + (a1 - a0) * k / n))
            for k in range(n + 1)]


def _bezier_points(pts, steps=8):
    out = [pts[0]]
    for i in range(0, len(pts) - 3, 3):
        p0, p1, p2, p3 = pts[i:i + 4]
        for k in range(1, steps + 1):
            t = k / steps
            a, b, c, d = (1 - t) ** 3, 3 * (1 - t) ** 2 * t, 3 * (1 - t) * t * t, t ** 3
            out.append((a * p0[0] + b * p1[0] + c * p2[0] + d * p3[0], a * p0[1] + b * p1[1] + c * p2[1] + d * p3[1]))
    return out


def graphic_nodes(prims: list[dsn.Primitive], fx, fy, ellipse_as: str = "lib") -> list[sexpr.SExpr]:
    """KiCad graphic nodes for Capture primitives; fx/fy map Capture units to the output frame."""
    out = []

    def P(x, y):
        return fx(x, y), fy(x, y)

    for p in prims:
        if p.kind == "line":
            out.append(make("polyline", _pts([P(*q) for q in p.points]), _stroke(), _fill()))
        elif p.kind == "rect":
            (x1, y1), (x2, y2) = p.points
            corners = [P(x1, y1), P(x2, y1), P(x2, y2), P(x1, y2), P(x1, y1)]
            if ellipse_as == "lib":
                a, b = P(x1, y1), P(x2, y2)
                out.append(make("rectangle", make("start", *a), make("end", *b), _stroke(),
                                _fill("background" if p.fill else "none")))
            else:
                out.append(make("polyline", _pts(corners), _stroke(), _fill()))
        elif p.kind == "ellipse":
            (x1, y1), (x2, y2) = p.points
            cx, cy, rx, ry = (x1 + x2) / 2, (y1 + y2) / 2, abs(x2 - x1) / 2, abs(y2 - y1) / 2
            if abs(rx - ry) < 1e-6 and ellipse_as == "lib":
                c = P(cx, cy)
                out.append(make("circle", make("center", *c), make("radius", mm(rx)), _stroke(),
                                _fill("background" if p.fill else "none")))
            else:
                out.append(make("polyline", _pts([P(x, y) for x, y in _ellipse_points(cx, cy, rx, ry)]),
                                _stroke(), _fill()))
        elif p.kind == "arc" and p.arc:
            x1, y1, x2, y2, sx, sy, ex, ey = p.arc
            cx, cy, rx, ry = (x1 + x2) / 2, (y1 + y2) / 2, abs(x2 - x1) / 2, abs(y2 - y1) / 2
            if rx <= 0 or ry <= 0:
                continue
            # Capture draws arcs counter-clockwise as seen on screen (y down)
            a0 = math.atan2(-(sy - cy) / ry, (sx - cx) / rx)
            a1 = math.atan2(-(ey - cy) / ry, (ex - cx) / rx)
            sweep = (a1 - a0) % (2 * math.pi) or 2 * math.pi
            pts = [(cx + rx * math.cos(a0 + sweep * k / 24), cy - ry * math.sin(a0 + sweep * k / 24))
                   for k in range(25)]
            if abs(rx - ry) < 1e-6 and ellipse_as == "lib":
                mid = pts[12]
                out.append(make("arc", make("start", *P(*pts[0])), make("mid", *P(*mid)),
                                make("end", *P(*pts[-1])), _stroke(), _fill()))
            else:
                out.append(make("polyline", _pts([P(x, y) for x, y in pts]), _stroke(), _fill()))
        elif p.kind in ("polyline", "polygon", "bezier") and len(p.points) >= 2:
            pts = _bezier_points(p.points) if p.kind == "bezier" and len(p.points) >= 4 else list(p.points)
            if p.kind == "polygon" and pts[0] != pts[-1]:
                pts.append(pts[0])
            out.append(make("polyline", _pts([P(*q) for q in pts]), _stroke(),
                            _fill("background" if p.kind == "polygon" and p.fill else "none")))
        elif p.kind == "text" and p.text:
            x, y = p.points[0]
            node = make("text", p.text, make("at", *P(x, y), 0), _font(justify=["left", "top"]))
            out.append(node)
    return out


# --- library symbols ------------------------------------------------------------------


def _pin_node(pin: dsn.Pin, number: str, show_name: bool, show_number: bool) -> sexpr.SExpr:
    sx, sy = pin.start
    hx, hy = pin.hot
    dx, dy_up = sx - hx, -(sy - hy)
    length = math.hypot(dx, dy_up)
    if length < 1e-9:
        angle = 0
    elif abs(dx) >= abs(dy_up):
        angle = 0 if dx > 0 else 180
    else:
        angle = 90 if dy_up > 0 else 270
    shape = "line"
    if pin.shape & 4 and pin.shape & 2:
        shape = "inverted_clock"
    elif pin.shape & 4:
        shape = "inverted"
    elif pin.shape & 2:
        shape = "clock"
    node = make("pin", Sym(ETYPES.get(pin.etype, "passive")), Sym(shape),
                make("at", mm(hx), mm(-hy), angle), make("length", round(length * U, 4)))
    if is_global_power(pin):
        # Capture's invisible power pin: joined to the net of its name, as KiCad's hidden power pins are
        node.append(make("hide", Sym("yes")))
    node += [make("name", pin_name(pin.name), _font()), make("number", number, _font())]
    return node


def is_global_power(pin: dsn.Pin) -> bool:
    return bool(pin.shape & 0x80) and pin.start == pin.hot and pin.etype == "power_in"


class SymbolLibrary:
    """Converted library parts, by (Capture part name, library); names unique in KiCad."""

    def __init__(self, design: dsn.Design, lib_name: str):
        self.d = design
        self.lib = lib_name
        self.by_key: dict[tuple[str, str, str], str] = {}
        self.nodes: dict[str, sexpr.SExpr] = {}
        self.geometry: dict[str, tuple] = {}
        self.unit_count: dict[str, int] = {}
        self.unit_pins: dict[str, dict[int, list[str]]] = {}
        self.power: dict[tuple[str, str], str] = {}

    def lib_id(self, name: str) -> str:
        return f"{self.lib}:{name}"

    def _signature(self, part: dsn.LibPart, pkg: dsn.Package | None) -> tuple:
        return (tuple((p.kind, tuple(p.points), p.arc, p.text) for p in part.primitives),
                tuple((p.name, p.start, p.hot, p.etype, p.shape) for p in part.pins),
                tuple(tuple(d.pins) for d in pkg.devices) if pkg else ())

    def symbol_for(self, inst: dsn.Instance) -> str:
        key = (inst.symbol, inst.library, inst.package)
        if key in self.by_key:
            return self.by_key[key]
        part = self.d.part(inst.symbol, inst.library)
        pkg = self.d.package(inst.package, inst.library) if inst.package else None
        if part is None:
            raise dsn.DsnError(f"{inst.reference}: symbol {inst.symbol!r} is not in the design cache")
        sig = self._signature(part, pkg) + (tuple(self.d.pin_number(*key, 1, p.index) for p in part.pins),)
        base = safe_name(inst.symbol)
        name = base
        k = 1
        while name in self.geometry and self.geometry[name] != sig:
            k += 1
            name = f"{base}_{k}"
        if name not in self.geometry:
            self.geometry[name] = sig
            self.nodes[name] = self._build(name, part, pkg, key)
        self.by_key[key] = name
        return name

    def _build(self, name: str, part: dsn.LibPart, pkg: dsn.Package | None,
               key: tuple[str, str, str]) -> sexpr.SExpr:
        devices = pkg.devices if pkg and pkg.devices else [dsn.Device("", [])]
        units = len(devices)
        prefix = (pkg.ref_prefix if pkg and pkg.ref_prefix else part.ref_prefix) or "U"
        node = make("symbol", name)
        if not part.show_pin_numbers:
            node.append(make("pin_numbers", make("hide", Sym("yes"))))
        pn = make("pin_names", make("offset", 0.508))
        if not part.show_pin_names:
            pn.append(make("hide", Sym("yes")))
        node.append(pn)
        node += [make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")), make("on_board", Sym("yes"))]
        x1, y1, x2, y2 = part.bbox
        node.append(make("property", "Reference", prefix, make("at", mm(x2) + 1.27, mm(-y1), 0), _font(justify=["left"])))
        node.append(make("property", "Value", safe_name(part.name), make("at", mm(x2) + 1.27, mm(-y1) - 2.54, 0),
                         _font(justify=["left"])))
        node.append(make("property", "Footprint", "", make("at", 0, 0, 0), _font(hide=True)))
        node.append(make("property", "Datasheet", "", make("at", 0, 0, 0), _font(hide=True)))
        src = Path(part.library.replace("\\", "/")).name if part.library else ""
        node.append(make("property", "Description", f"OrCAD {safe_name(part.name)}" + (f" ({src})" if src else ""),
                         make("at", 0, 0, 0), _font(hide=True)))
        gfx = make("symbol", f"{name}_0_1")
        gfx += graphic_nodes(part.primitives, lambda x, y: mm(x), lambda x, y: mm(-y))
        node.append(gfx)

        numbers = {(u, pin.index): self.d.pin_number(*key, u, pin.index)
                   for u in range(1, units + 1) for pin in part.pins}

        common = set()
        if units > 1:
            for pin in part.pins:
                nums = {numbers[u, pin.index] for u in range(1, units + 1)}
                if len(nums) == 1:
                    common.add(pin.index)
        per_unit: dict[int, list[str]] = defaultdict(list)
        if common:
            for pin in part.pins:
                if pin.index in common:
                    num = numbers[1, pin.index]
                    gfx.append(_pin_node(pin, num, part.show_pin_names, part.show_pin_numbers))
                    for u in range(1, units + 1):
                        per_unit[u].append(num)
        for u in range(1, units + 1):
            un = make("symbol", f"{name}_{u}_1")
            for pin in part.pins:
                if pin.index in common:
                    continue
                num = numbers[u, pin.index]
                un.append(_pin_node(pin, num, part.show_pin_names, part.show_pin_numbers))
                per_unit[u].append(num)
            node.append(un)
        self.unit_count[name] = units
        self.unit_pins[name] = dict(per_unit)
        return node

    def power_symbol(self, graphic: dsn.Graphic) -> tuple[str, tuple[float, float]]:
        """A power symbol for a Capture global; returns (name, connection point in symbol units)."""
        sym = self.d.symbols.get(graphic.symbol)
        net = graphic.name or graphic.symbol
        key = (net, graphic.symbol)
        pins = sym.props.get("pins", []) if sym else []
        hot = pins[0].hot if pins else (graphic.w / 2, 0)
        if key in self.power:
            return self.power[key], hot
        name = "PWR_" + re.sub(r"[^A-Za-z0-9_+\-.]", "_", net)
        if any(v == name for v in self.power.values()):
            name += "_" + re.sub(r"[^A-Za-z0-9]", "_", graphic.symbol)
        px, py = hot
        node = make("symbol", name, make("power"), make("pin_numbers", make("hide", Sym("yes"))),
                    make("pin_names", make("offset", 0), make("hide", Sym("yes"))),
                    make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")), make("on_board", Sym("yes")))
        node.append(make("property", "Reference", "#PWR", make("at", 0, 2.54, 0), _font(hide=True)))
        node.append(make("property", "Value", net, make("at", 0, 3.81, 0), _font()))
        node.append(make("property", "Footprint", "", make("at", 0, 0, 0), _font(hide=True)))
        node.append(make("property", "Datasheet", "", make("at", 0, 0, 0), _font(hide=True)))
        node.append(make("property", "Description", f"Power net {net} (OrCAD {graphic.symbol})",
                         make("at", 0, 0, 0), _font(hide=True)))
        gfx = make("symbol", f"{name}_0_1")
        gfx += graphic_nodes(sym.primitives if sym else [], lambda x, y: mm(x - px), lambda x, y: mm(-(y - py)))
        node.append(gfx)
        node.append(make("symbol", f"{name}_1_1",
                         make("pin", Sym("power_in"), Sym("line"), make("at", 0, 0, 0), make("length", 0),
                              make("hide", Sym("yes")), make("name", net, _font()), make("number", "1", _font()))))
        self.nodes[name] = node
        self.unit_count[name] = 1
        self.unit_pins[name] = {1: ["1"]}
        self.power[key] = name
        return name, hot

    def library_text(self) -> str:
        doc = make("kicad_symbol_lib", make("version", 20241209), make("generator", "kicad_mcp"),
                   make("generator_version", "10.0"))
        doc += [self.nodes[k] for k in sorted(self.nodes)]
        return sexpr.dumps(doc)

    def embedded(self, names: set[str]) -> sexpr.SExpr:
        libs = make("lib_symbols")
        for n in sorted(names):
            node = [Sym("symbol"), self.lib_id(n)] + list(self.nodes[n][2:])
            libs.append(node)
        return libs


# --- sheets ---------------------------------------------------------------------------


def _on_segment(p, a, b) -> bool:
    (x, y), (x1, y1), (x2, y2) = p, a, b
    if (x, y) in (a, b):
        return False
    if x1 == x2 == x:
        return min(y1, y2) < y < max(y1, y2)
    if y1 == y2 == y:
        return min(x1, x2) < x < max(x1, x2)
    cross = (x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)
    return cross == 0 and min(x1, x2) <= x <= max(x1, x2) and min(y1, y2) <= y <= max(y1, y2)


_BUS = re.compile(r"(.*)\[(\d+)(?:\.\.|:|-)(\d+)\]")


def bus_members(name: str) -> list[str]:
    """D[0..7] -> D0 ... D7; [] for a name that is no bus."""
    m = _BUS.fullmatch(name)
    if not m:
        return []
    a, b = int(m.group(2)), int(m.group(3))
    return [f"{m.group(1)}{i}" for i in range(a, b + (1 if b >= a else -1), 1 if b >= a else -1)]


def _nearest_on_wires(pt, wires: list[dsn.Wire]) -> tuple[float, float]:
    best, bd = pt, None
    x, y = pt
    for w in wires:
        ax, ay, bx, by = w.x1, w.y1, w.x2, w.y2
        dx, dy = bx - ax, by - ay
        L = dx * dx + dy * dy
        t = 0 if L == 0 else max(0.0, min(1.0, ((x - ax) * dx + (y - ay) * dy) / L))
        qx, qy = ax + t * dx, ay + t * dy
        d = (qx - x) ** 2 + (qy - y) ** 2
        if bd is None or d < bd:
            bd, best = d, (qx, qy)
    return best


def _open_end(w: dsn.Wire, wires: list[dsn.Wire], taken: set[tuple[int, int]]) -> tuple[int, int] | None:
    """An end of the wire that meets nothing, neither another wire nor a point in `taken`."""
    a, b = (w.x1, w.y1), (w.x2, w.y2)
    for p in (b, a):
        if a != b and p not in taken and not any(
                p in ((o.x1, o.y1), (o.x2, o.y2)) or _on_segment(p, (o.x1, o.y1), (o.x2, o.y2)) for o in wires if o is not w):
            return p
    return None


def _off_crossing(at: tuple[int, int], w: dsn.Wire, wires: list[dsn.Wire]) -> tuple[int, int]:
    """The point of `w` nearest to `at` that no wire of another net passes: a label on a crossing joins both in KiCad."""
    others = [((o.x1, o.y1), (o.x2, o.y2)) for o in wires if not o.bus and o.net != w.net]

    def crossed(p):
        return any(p in ends or _on_segment(p, *ends) for ends in others)

    if not crossed(at):
        return at
    n = max(abs(w.x2 - w.x1), abs(w.y2 - w.y1)) // GRID
    spots = [(w.x1 + (w.x2 - w.x1) * k // n, w.y1 + (w.y2 - w.y1) * k // n) for k in range(n + 1)] if n else []
    return min((p for p in spots if not crossed(p)), key=lambda p: abs(p[0] - at[0]) + abs(p[1] - at[1]), default=at)


def graphic_offset(code: int, w: int, h: int, x: int, y: int) -> tuple[float, float]:
    """Page position of a graphic's library origin from its stored top-left corner."""
    corners = [orc(code, cx, cy) for cx, cy in ((0, 0), (w, 0), (0, h), (w, h))]
    return x - min(c[0] for c in corners), y - min(c[1] for c in corners)


class SheetWriter:
    def __init__(self, design: dsn.Design, lib: SymbolLibrary, project: str, root_uuid: str, version: int,
                 global_names: set[str], footprints: dict[str, tuple[str, str]], pin_labels: dict | None = None,
                 board_footprints: dict[str, str] | None = None):
        self.d = design
        self.lib = lib
        self.project = project
        self.root_uuid = root_uuid
        self.version = version
        self.global_names = global_names
        self.footprints = footprints
        self.pin_labels = pin_labels or {}
        self.board_footprints = board_footprints or {}
        self.pwr = 0
        self.report: dict = defaultdict(list)

    def page_doc(self, page: dsn.Page, index: int, path: str, children: dict | None = None) -> sexpr.SExpr:
        """`path` is the sheet's instance path; `children` maps id(page) of a block's page to (file, uuid, number)."""
        doc = make("kicad_sch", make("version", self.version), make("generator", "kicad_mcp"),
                   make("generator_version", "10.0"), make("uuid", uid("page", self.project, *filter(None, (page.scope,)), page.name)))
        doc.append(_paper(page))
        doc.append(make("title_block", make("title", page.name),
                        make("comment", 1, f"Imported from OrCAD Capture: {self.d.path.name}")))
        body: list[sexpr.SExpr] = []
        used: set[str] = set()
        # wires and buses
        ends: dict[tuple[tuple[int, int], int], int] = defaultdict(int)     # (point, net) -> wire ends there
        segs = []
        for w in page.wires:
            kind = "bus" if w.bus else "wire"
            body.append(make(kind, _pts([(pm(w.x1), pm(w.y1)), (pm(w.x2), pm(w.y2))]), _stroke(),
                             make("uuid", uid(path, "w", w.x1, w.y1, w.x2, w.y2, len(body)))))
            ends[(w.x1, w.y1), w.net] += 1
            ends[(w.x2, w.y2), w.net] += 1
            segs.append(((w.x1, w.y1), (w.x2, w.y2), w.net))
        for e in page.bus_entries:
            x1, y1, x2, y2 = e
            body.append(make("bus_entry", make("at", pm(x1), pm(y1)), make("size", mm(x2 - x1), mm(y2 - y1)),
                             _stroke(), make("uuid", uid(path, "be", *e))))
        # symbols
        pin_points: list[tuple[int, int]] = []
        for inst in page.instances:
            try:
                node, pts = self.instance(inst, path)
            except dsn.DsnError as exc:
                self.report["skipped_parts"].append({"reference": inst.reference, "page": page.name, "why": str(exc)})
                continue
            used.add(self.lib.by_key[(inst.symbol, inst.library, inst.package)])
            pin_points += pts
            body.append(node)
        # power symbols
        for g in page.globals:
            name, node, at = self.power(g, path)
            used.add(name)
            body.append(node)
            pin_points.append(at)
        # hierarchical blocks
        for b in page.blocks:
            body.append(self.block(b, path, (children or {}).get(id(b.child))))
            pin_points += [(px, py) for _i, px, py, wire in b.pins if wire]
        # ports, off-page connectors: global labels at their connection point; on a block's page
        # a port is the block's pin, and an off-page connector has no other page to reach
        for g in page.ports + page.offpage:
            sym = self.d.symbols.get(g.symbol)
            pins = sym.props.get("pins", []) if sym else []
            code = g.rotation | (4 if g.mirror else 0)
            ox, oy = graphic_offset(code, g.w, g.h, g.x, g.y)
            hx, hy = pins[0].hot if pins else (0, g.h / 2)
            tx, ty = orc(code, hx, hy)
            at = (ox + tx, oy + ty)
            cx, cy = orc(code, g.w / 2, g.h / 2)
            angle = _text_angle((ox + cx) - at[0], (oy + cy) - at[1])
            kind = "global_label" if not page.scope else "hierarchical_label" if g.kind == dsn.PORT else "label"
            body.append(_label(kind, g.name, at, angle, uid(path, "port", g.name, *at),
                               None if kind == "label" else "passive"))
            pin_points.append(at)
        # net aliases. A bus drawn with several ranges (AB[0..15], and AB[8..15] on a branch) keeps the
        # widest one's label: KiCad would pair the members of two by position, AB0 with AB8.
        ranges: dict[int, set[str]] = defaultdict(set)
        for w in page.wires:
            if w.bus:
                ranges[w.net] |= {a[0] for a in w.aliases}
        widest = {net: max(sorted(names), key=lambda n: len(bus_members(n))) for net, names in ranges.items() if names}
        # A wire's name goes to its open end if it has one: there KiCad calls the end connected,
        # while a label further along, where Capture often has it, leaves an ERC warning.
        taken = {(round(x), round(y)) for x, y in pin_points}
        taken |= {(px, py) for part in [*page.instances, *page.blocks] for _i, px, py, _wire in part.pins}
        taken |= {p for x1, y1, x2, y2 in page.bus_entries for p in ((x1, y1), (x2, y2))}
        taken |= {(x, y) for x, y in page.no_connects}
        for w in page.wires:
            for name, ax, ay, _rot in w.aliases:
                at = _nearest_on_wires((ax, ay), [w])
                at = (round(at[0]), round(at[1]))
                if not w.bus:
                    at = _off_crossing(at, w, page.wires)
                horizontal = w.y1 == w.y2
                if w.bus and name != widest[w.net]:
                    body.append(make("text", name, make("exclude_from_sim", Sym("no")), make("at", pm(ax), pm(ay), 0),
                                     _font(justify=["left"]), make("uuid", uid(path, "busname", name, *at))))
                    continue
                angle = (0 if ax >= at[0] else 180) if horizontal else (90 if ay <= at[1] else 270)
                kind = "global_label" if name in self.global_names and not page.scope else "label"
                end = None if w.bus else _open_end(w, page.wires, taken)
                if end:
                    taken.add(end)          # a second name of the wire stays where it is
                    at = end
                    dx, dy = w.x1 + w.x2 - 2 * end[0], w.y1 + w.y2 - 2 * end[1]     # towards the other end
                    # a plain label's text runs back over the wire; a global label's box points away from it
                    angle = _text_angle(dx, dy) if kind == "label" else _text_angle(-dx, -dy)
                body.append(_label(kind, name, at, angle, uid(path, "alias", name, *at),
                                   "passive" if kind == "global_label" else None))
        # shared pins of multi-unit parts left unwired on this unit: the wired copy's net
        for x, y, dx, dy, name, is_global in self.pin_labels.get(index, []):
            kind = "global_label" if is_global else "label"
            body.append(_label(kind, name, (x, y), _text_angle(dx, dy), uid(path, "shared", name, x, y),
                               "passive" if is_global else None))
        # no-connect markers
        for x, y in page.no_connects:
            body.append(make("no_connect", make("at", pm(x), pm(y)), make("uuid", uid(path, "nc", x, y))))
        # junctions: three or more ends at a point, or an end / connected pin in the middle of a wire.
        # Only within a net: a bus corner or a wire end met by a wire just passing by is no connection.
        junctions = {p for (p, _net), n in ends.items() if n >= 3}
        for p, net in list(ends) + [(p, None) for p in pin_points]:
            p = (round(p[0]), round(p[1]))
            if any(_on_segment(p, a, b) for a, b, of in segs if net in (None, of)):
                junctions.add(p)
        for x, y in sorted(junctions):
            body.append(make("junction", make("at", pm(x), pm(y)), make("diameter", 0), make("color", 0, 0, 0, 0),
                             make("uuid", uid(path, "j", x, y))))
        # free text and drawings
        for g in page.graphics:
            # a graphic's primitives are in page coordinates already
            fx = lambda x, y: pm(x)  # noqa: E731
            fy = lambda x, y: pm(y)  # noqa: E731
            for n in graphic_nodes(g.primitives, fx, fy, ellipse_as="sheet"):
                if n[0] == Sym("text"):
                    n.insert(2, make("exclude_from_sim", Sym("no")))
                n.append(make("uuid", uid(path, "g", len(body))))
                body.append(n)
        doc.append(self.lib.embedded(used))
        doc += body
        return doc

    def block(self, b: dsn.Block, path: str, child: tuple[str, str, str] | None) -> sexpr.SExpr:
        """A hierarchical block: a sheet symbol with its pins, or just the box when its schematic did not follow."""
        code = b.orientation & 7
        corners = [orc(code, cx, cy) for cx, cy in ((b.part.bbox[0], b.part.bbox[1]), (b.part.bbox[2], b.part.bbox[3]))]
        w, h = abs(corners[0][0] - corners[1][0]), abs(corners[0][1] - corners[1][1])
        if child is None:
            self.report["blocks_without_schematic"].append(b.reference)
            pts = [(b.x, b.y), (b.x + w, b.y), (b.x + w, b.y + h), (b.x, b.y + h), (b.x, b.y)]
            return make("polyline", _pts([(pm(x), pm(y)) for x, y in pts]), _stroke(), _fill(),
                        make("uuid", uid(path, "block", b.reference)))
        fname, sheet_uuid, number = child
        left = _font(justify=["left"])
        node = make("sheet", make("at", pm(b.x), pm(b.y)), make("size", mm(w), mm(h)),
                    make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")), make("on_board", Sym("yes")),
                    make("dnp", Sym("no")), make("stroke", make("width", 0.1524), make("type", Sym("solid"))),
                    make("fill", make("color", 0, 0, 0, 0)), make("uuid", sheet_uuid),
                    make("property", "Sheetname", b.reference, make("at", pm(b.x), pm(b.y) - 0.7, 0),
                         _font(justify=["left", "bottom"])),
                    make("property", "Sheetfile", fname, make("at", pm(b.x), pm(b.y + h) + 0.6, 0),
                         _font(justify=["left", "top"])))
        names = {p.index: p.name for p in b.part.pins}
        for idx, px, py, _wire in b.pins:
            side = 180 if px <= b.x else 0 if px >= b.x + w else 90 if py <= b.y else 270
            node.append(make("pin", names.get(idx, str(idx)), Sym("passive"), make("at", pm(px), pm(py), side),
                             make("uuid", uid(path, "blockpin", b.reference, idx)),
                             left if side in (180, 270) else _font(justify=["right"])))
        node.append(make("instances", make("project", self.project, make("path", path, make("page", number)))))
        return node

    def instance(self, inst: dsn.Instance, path: str) -> tuple[sexpr.SExpr, list[tuple[float, float]]]:
        name = self.lib.symbol_for(inst)
        part = self.d.part(inst.symbol, inst.library)
        code = inst.orientation & 7
        corners = [orc(code, cx, cy) for cx, cy in ((part.bbox[0], part.bbox[1]), (part.bbox[2], part.bbox[3]))]
        ox = inst.x - min(c[0] for c in corners)
        oy = inst.y - min(c[1] for c in corners)
        # the pins say where the origin is better than the bbox does: check and prefer them
        byidx = {p.index: p for p in part.pins}
        for idx, px, py, _w in inst.pins:
            p = byidx.get(idx)
            if p is None:
                continue
            tx, ty = orc(code, *p.hot)
            if (px - tx, py - ty) != (ox, oy):
                self.report["origin_from_pins"].append(inst.reference)
                ox, oy = px - tx, py - ty
            break
        angle, mirror = PLACEMENT[code]
        units = self.lib.unit_count.get(name, 1)
        unit = inst.unit if 1 <= inst.unit <= units else 1
        ref = inst.reference
        fp_orcad = inst.props.get("PCB Footprint", "") or (self.d.package(inst.package, inst.library).footprint
                                                           if self.d.package(inst.package, inst.library) else "")
        fp, how = self.footprints.get(fp_orcad + "|" + inst.package, ("", ""))
        if ref in self.board_footprints:        # the part's own footprint, read from the Layout board
            fp, how = self.board_footprints[ref], "layout"
        node = make("symbol", make("lib_id", self.lib.lib_id(name)), make("at", pm(ox), pm(oy), angle))
        if mirror:
            node.append(make("mirror", Sym(mirror)))
        node += [make("unit", unit), make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")),
                 make("on_board", Sym("yes")), make("dnp", Sym("no")),
                 make("uuid", uid(path, "sym", ref, unit))]
        shown = {d.name.lower(): d for d in inst.display}

        def field(fname, value, disp_key, hide):
            d = shown.get(disp_key.lower())
            if d is not None and d.visible and value:
                return _field(fname, value, inst.x + d.x, inst.y + d.y, d.rotation, angle)
            return make("property", fname, value, make("at", pm(ox), pm(oy), 0), _font(hide=hide))

        node.append(field("Reference", ref, "Part Reference", False))
        node.append(field("Value", inst.value or safe_name(inst.symbol), "Value", False))
        node.append(field("Footprint", fp, "", True))
        # the part's own Datasheet property is KiCad's field: a second one would be renamed Datasheet_1
        node.append(field("Datasheet", inst.props.get("Datasheet", ""), "Datasheet", True))
        node.append(field("OrCAD_Footprint", fp_orcad, "PCB Footprint", True))
        for k, v in inst.props.items():
            if k in IGNORED_PROPS or k in FIELDS or not v or k.upper().startswith("COMP"):
                continue
            node.append(field(k, v, k, True))
        for num in self.lib.unit_pins.get(name, {}).get(unit, []):
            node.append(make("pin", num, make("uuid", uid(path, "pin", ref, unit, num))))
        node.append(make("instances", make("project", self.project,
                                           make("path", path, make("reference", ref), make("unit", unit)))))
        pts = []
        for idx, px, py, wire in inst.pins:
            if wire:
                pts.append((px, py))
        return node, pts

    def power(self, g: dsn.Graphic, path: str):
        name, hot = self.lib.power_symbol(g)
        code = g.rotation | (4 if g.mirror else 0)
        ox, oy = graphic_offset(code, g.w, g.h, g.x, g.y)
        tx, ty = orc(code, *hot)
        at = (ox + tx, oy + ty)
        angle, mirror = PLACEMENT[code]
        self.pwr += 1
        ref = f"#PWR{self.pwr:04d}"
        node = make("symbol", make("lib_id", self.lib.lib_id(name)), make("at", pm(at[0]), pm(at[1]), angle))
        if mirror:
            node.append(make("mirror", Sym(mirror)))
        node += [make("unit", 1), make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")),
                 make("on_board", Sym("yes")), make("dnp", Sym("no")), make("uuid", uid(path, "pwr", ref))]
        node.append(make("property", "Reference", ref, make("at", pm(at[0]), pm(at[1]), 0), _font(hide=True)))
        disp = next((d for d in g.props.get("display", []) if d.name == "Name"), None)
        if disp is not None and disp.visible:
            node.append(_field("Value", g.name, g.x + disp.x, g.y + disp.y, disp.rotation, angle))
        else:
            node.append(make("property", "Value", g.name, make("at", pm(at[0]), pm(at[1]), 0), _font(hide=True)))
        node.append(make("property", "Footprint", "", make("at", pm(at[0]), pm(at[1]), 0), _font(hide=True)))
        node.append(make("property", "Datasheet", "", make("at", pm(at[0]), pm(at[1]), 0), _font(hide=True)))
        node.append(make("pin", "1", make("uuid", uid(path, "pwrpin", ref))))
        node.append(make("instances", make("project", self.project,
                                           make("path", path, make("reference", ref), make("unit", 1)))))
        return name, node, at


def _field(name: str, value: str, x: float, y: float, rotation: int, symbol_angle: int) -> sexpr.SExpr:
    """A visible field where Capture shows it: (x, y) is the text's top-left corner on the page,
    `rotation` its absolute quarter turns. Centred, so KiCad's flips for rotated or mirrored
    symbols cannot move it; the angle is stored relative to the symbol's, as KiCad reads it."""
    vertical = bool(rotation & 1)
    w = len(value) * FIELD_FONT * 0.78 / U
    h = FIELD_FONT / U
    cx, cy = (x + w / 2, y + h / 2) if not vertical else (x + h / 2, y - w / 2)
    absolute = 90 if vertical else 0
    rel = (absolute - symbol_angle) % 180
    return make("property", name, value, make("at", pm(cx), pm(cy), rel), _font(FIELD_FONT))


def _text_angle(dx: float, dy: float) -> int:
    if abs(dx) >= abs(dy):
        return 0 if dx >= 0 else 180
    return 270 if dy > 0 else 90


def _label(kind: str, name: str, at, angle: int, u: str, shape: str | None) -> sexpr.SExpr:
    just = {0: ["left"], 180: ["right"], 90: ["left"], 270: ["right"]}[angle]
    node = make(kind, name)
    if shape:
        node.append(make("shape", Sym(shape)))
    node += [make("at", pm(at[0]), pm(at[1]), angle)]
    if kind == "global_label":
        node.append(make("fields_autoplaced", Sym("yes")))
    node.append(_font(justify=just))
    node.append(make("uuid", u))
    return node


def _paper(page: dsn.Page) -> sexpr.SExpr:
    w, h = page.width * 0.0254 + 2 * MARGIN * U, page.height * 0.0254 + 2 * MARGIN * U
    for name, (pw, ph) in (("A4", (297, 210)), ("A3", (420, 297)), ("A2", (594, 420)), ("A1", (841, 594)),
                           ("A", (279.4, 215.9)), ("B", (431.8, 279.4)), ("C", (558.8, 431.8)),
                           ("D", (863.6, 558.8))):
        if w <= pw + 0.5 and h <= ph + 0.5 and w >= pw * 0.97:
            return make("paper", name)
    return make("paper", "User", round(w, 2), round(h, 2))
