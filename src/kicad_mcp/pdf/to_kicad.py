"""Write recognised pages (recognise.Circuit) as KiCad schematic sheets and a symbol library.

The drawing is moved onto KiCad's 1.27 mm grid by its own measured grid: a
point n grid steps from the page's origin goes n * 1.27 mm from the sheet's,
so every wire end and pin lands on KiCad's grid and connects. Symbols are
built from the marks the page drew for each part, one library symbol for each
distinct drawing, placed unrotated where the part stood.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict

from .. import sexpr
from ..orcad.to_kicad import _font, _pts, _stroke, uid
from ..sexpr import Sym, make
from .reader import Stroke, Text
from .recognise import Circuit, NetName, Part
from .recognise import netlist as recognise_netlist

STEP = 1.27
UNIT = "\x1f"                   # between a designator and its unit's number, from a source that states it
MARGIN = 10                     # grid steps between the drawing and KiCad's frame
FLAG_TEXT = 3.81                # PWR_FLAG value above the diamond, as in KiCad's power library
PAPERS = (("A4", 297, 210), ("A3", 420, 297), ("A2", 594, 420), ("A1", 841, 594), ("A0", 1189, 841))


def kicad_ref(ref: str) -> tuple[str, int]:
    """'U1B' or 'U1-B' -> ('U1', 2): a trailing letter after the number is the unit. A reader that knows the unit writes
    it after UNIT instead."""
    if UNIT in ref:
        base, unit = ref.split(UNIT)
        return base, int(unit)
    m = re.fullmatch(r"([A-Z]+\d+)-?([A-Z])", ref)
    return (m.group(1), ord(m.group(2)) - 64) if m else (ref, 1)


def kicad_text(text: str) -> str:
    return text.replace("\n", " ")


def _body_angle(gfx: list) -> int:
    """The pin angle that says where a power symbol's drawing lies: KiCad's pin angle points into the body.

    Whatever turns a symbol by its pin (a ground turned to point down) goes wrong where the two disagree.
    """
    pts = [(float(p[1]), float(p[2])) for g in gfx for p in sexpr.children(sexpr.child(g, "pts"), "xy")]
    if not pts:
        return 0
    x, y = ((min(v) + max(v)) / 2 for v in zip(*pts))
    if abs(x) >= abs(y):
        return 180 if x < 0 else 0
    return 90 if y > 0 else 270


class Frame:
    """Page mm (y down) to sheet mm on KiCad's grid."""

    def __init__(self, c: Circuit):
        self.g = c.grid
        self.ox, self.oy = c.origin
        xs = [0, c.page.width]
        ys = [0, c.page.height]
        self.x0 = math.floor((min(xs) - self.ox) / self.g) - MARGIN
        self.y0 = math.floor((min(ys) - self.oy) / self.g) - MARGIN
        w = ((max(xs) - self.ox) / self.g - self.x0 + MARGIN) * STEP
        h = ((max(ys) - self.oy) / self.g - self.y0 + MARGIN) * STEP
        self.paper = next(((n, pw, ph) for n, pw, ph in PAPERS if w <= pw and h <= ph), None)
        if self.paper is None:
            self.paper = ("User", round(w, 2), round(h, 2))
        # centre the drawing on the sheet, by whole grid steps
        _, pw, ph = self.paper
        self.x0 -= int((pw - w) / 2 / STEP)
        self.y0 -= int((ph - h) / 2 / STEP)
        self.scale = STEP / self.g

    def at(self, p) -> tuple[float, float]:
        return (round(((p[0] - self.ox) / self.g - self.x0) * STEP, 4),
                round(((p[1] - self.oy) / self.g - self.y0) * STEP, 4))

    def grid(self, p) -> tuple[float, float]:
        """A connection point: exactly on KiCad's grid."""
        x, y = self.at(p)
        return round(round(x / STEP) * STEP, 4), round(round(y / STEP) * STEP, 4)

    def size(self, mm: float) -> float:
        """A PDF font size is the em; KiCad's is about the height of a capital."""
        return round(max(mm * self.scale * 0.72, 0.5), 2)

    def paper_node(self) -> sexpr.SExpr:
        name, w, h = self.paper
        return make("paper", name) if name != "User" else make("paper", "User", w, h)


def _angle(dx: float, dy_up: float) -> int:
    if abs(dx) >= abs(dy_up):
        return 0 if dx >= 0 else 180
    return 90 if dy_up > 0 else 270


class Library:
    """One symbol for each distinct drawing; multi-unit parts (U1A, U1B) share one with a unit each."""

    def __init__(self, name: str, reserved=(), origin: str = "a PDF schematic"):
        self.lib = name
        self.origin = origin
        self.reserved = set(reserved)                  # names the library file already holds
        self.nodes: dict[str, sexpr.SExpr] = {}
        self.by_shape: dict[tuple, str] = {}
        self.units: dict[str, int] = {}
        self.power: dict[tuple, str] = {}
        self.power_flag: str | None = None

    def lib_id(self, name: str) -> str:
        return f"{self.lib}:{name}"

    def _name(self, base: str) -> str:
        base = re.sub(r"[^A-Za-z0-9_+\-.]", "_", base).strip("_") or "PART"
        name, k = base, 1
        while name in self.nodes or name in self.reserved:
            k += 1
            name = f"{base}_{k}"
        return name

    @staticmethod
    def _graphics(strokes: list[Stroke], frame: Frame, anchor) -> list[sexpr.SExpr]:
        out = []
        for s in strokes:
            pts = [frame.at(p) for p in s.points]
            pts = [(round(x - anchor[0], 2), round(-(y - anchor[1]), 2)) for x, y in pts]
            # a stroked outline with a fill is a body's background; a fill alone is solid (arrowheads, dots)
            fill = ("background" if s.stroked else "outline") if s.filled else "none"
            out.append(make("polyline", _pts(pts), _stroke(), make("fill", make("type", Sym(fill)))))
        return out

    def _pins(self, part: Part, frame: Frame, anchor) -> list[sexpr.SExpr]:
        out = []
        for pin in part.pins:
            at = frame.grid(pin.at)
            inner = frame.at(pin.inner)
            dx, dy_up = inner[0] - at[0], -(inner[1] - at[1])
            angle = _angle(dx, dy_up)
            length = abs(dx) if angle in (0, 180) else abs(dy_up)
            out.append(make("pin", Sym(pin.kind), Sym("line"),
                            make("at", round(at[0] - anchor[0], 4), round(-(at[1] - anchor[1]), 4), angle),
                            make("length", round(length, 4)),
                            make("name", pin.name or "~", _font()), make("number", pin.number, _font())))
        return out

    def symbol(self, group: list[Part], frames: list[Frame], value: str) -> tuple[str, list]:
        """The library symbol for a part (all its units, each on the page `frames` gives), and each
        unit's anchor on its sheet."""
        anchors = []
        units = []
        for part, frame in zip(group, frames):
            # the first pin, on the grid, so that parts drawn alike come out alike
            first = min(part.pins, key=lambda q: (q.number.zfill(4), q.at)).at if part.pins else part.box[:2]
            anchor = frame.grid(first)
            anchors.append(anchor)
            units.append((self._graphics(part.art, frame, anchor), self._pins(part, frame, anchor)))
        named = any(p.name for part in group for p in part.pins)
        numbered = all(part.numbered for part in group)
        shape = (sexpr.dumps([n for gfx, pins in units for n in gfx + pins] or [[sexpr.Sym("empty")]]), named, numbered)
        if shape in self.by_shape:
            return self.by_shape[shape], anchors
        prefix = re.match(r"[A-Z]*", kicad_ref(group[0].ref)[0]).group() or "U"
        name = self._name(group[0].kind if group[0].kind in ("R", "C", "L") else value or prefix)
        node = make("symbol", name)
        if not numbered:
            node.append(make("pin_numbers", make("hide", Sym("yes"))))
        pn = make("pin_names", make("offset", 0.508))
        if not named:
            pn.append(make("hide", Sym("yes")))
        node.append(pn)
        node += [make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")), make("on_board", Sym("yes"))]
        for field, text, hide in (("Reference", prefix, False), ("Value", name, False), ("Footprint", "", True),
                                  ("Datasheet", "", True), ("Description", f"Drawn from {self.origin}", True)):
            node.append(make("property", field, text, make("at", 0, 0, 0), _font(hide=hide)))
        for k, (gfx, pins) in enumerate(units, 1):
            node.append(make("symbol", f"{name}_{k}_1", *gfx, *pins))
        self.nodes[name] = node
        self.units[name] = len(units)
        self.by_shape[shape] = name
        return name, anchors

    def power_symbol(self, n: NetName, frame: Frame) -> str:
        """The net's symbol with the page's drawing in it, so it moves with the symbol in KiCad."""
        anchor = frame.grid(n.at)
        gfx = self._graphics(n.art, frame, anchor)
        key = (n.name, sexpr.dumps(gfx) if gfx else "")
        if key in self.power:
            return self.power[key]
        name = self._name("PWR_" + n.name)
        node = make("symbol", name, make("power"), make("pin_numbers", make("hide", Sym("yes"))),
                    make("pin_names", make("offset", 0), make("hide", Sym("yes"))),
                    make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")), make("on_board", Sym("yes")))
        for field, text, hide in (("Reference", "#PWR", True), ("Value", n.name, False), ("Footprint", "", True),
                                  ("Datasheet", "", True), ("Description", f"Power net {n.name}", True)):
            node.append(make("property", field, text, make("at", 0, 0, 0), _font(hide=hide)))
        node.append(make("symbol", f"{name}_0_1", *gfx))
        node.append(make("symbol", f"{name}_1_1",
                         make("pin", Sym("power_in"), Sym("line"), make("at", 0, 0, _body_angle(gfx)), make("length", 0),
                              make("hide", Sym("yes")), make("name", n.name, _font()), make("number", "1", _font()))))
        self.nodes[name] = node
        self.units[name] = 1
        self.power[key] = name
        return name

    def power_flag_symbol(self) -> str:
        if self.power_flag:
            return self.power_flag
        name = self._name("PWR_FLAG")
        node = make("symbol", name, make("pin_numbers", make("hide", Sym("yes"))),
                    make("pin_names", make("offset", 0), make("hide", Sym("yes"))),
                    make("exclude_from_sim", Sym("no")), make("in_bom", Sym("no")), make("on_board", Sym("no")))
        for field, text, at in (("Reference", "#FLG", (0, 0)), ("Value", "PWR_FLAG", (0, FLAG_TEXT)),
                                ("Footprint", "", (0, 0)), ("Datasheet", "", (0, 0)),
                                ("Description", "ERC power source marker", (0, 0))):
            node.append(make("property", field, text, make("at", *at, 0), _font(hide=field != "Value")))
        # KiCad's own PWR_FLAG drawing: a stem with a diamond on top
        node.append(make("symbol", f"{name}_0_1",
                         make("polyline", _pts([(0, 0), (0, 1.27), (-1.016, 1.905), (0, 2.54), (1.016, 1.905), (0, 1.27)]),
                              _stroke(), make("fill", make("type", Sym("none"))))))
        node.append(make("symbol", f"{name}_1_1",
                         make("pin", Sym("power_out"), Sym("line"), make("at", 0, 0, 0), make("length", 0),
                              make("hide", Sym("yes")), make("name", "PWR_FLAG", _font()),
                              make("number", "1", _font()))))
        self.nodes[name] = node
        self.units[name] = 1
        self.power_flag = name
        return name

    def library_text(self) -> str:
        doc = make("kicad_symbol_lib", make("version", 20241209), make("generator", "kicad_mcp"),
                   make("generator_version", "10.0"))
        doc += [self.nodes[k] for k in sorted(self.nodes)]
        return sexpr.dumps(doc)

    def embedded(self, names: set[str]) -> sexpr.SExpr:
        libs = make("lib_symbols")
        for n in sorted(names):
            libs.append([Sym("symbol"), self.lib_id(n)] + list(self.nodes[n][2:]))
        return libs


def _font_node(size: float, paint: tuple | None = None) -> sexpr.SExpr:
    node = make("font", make("size", size, size))
    if paint:
        node.append(make("color", *paint, 1))
    return node


def _text_node(kind: str, t: Text, frame: Frame, u: str, value: str | None = None) -> sexpr.SExpr:
    x, y = frame.at((t.x, t.y))
    size = frame.size(t.size)
    eff = make("effects", _font_node(size, t.paint), [Sym("justify"), Sym("left"), Sym("bottom")])
    if kind == "text":
        return make("text", kicad_text(value or t.text), make("exclude_from_sim", Sym("no")),
                    make("at", x, y, t.angle), eff, make("uuid", u))
    return make("property", kind, value if value is not None else t.text, make("at", x, y, t.angle), eff)


class SheetWriter:
    def __init__(self, lib: Library, project: str, root_uuid: str, version: int, global_names: set[str],
                 frames: dict[int, Frame], drive_power_nets: bool = True):
        self.frames = frames                                   # by id() of each part
        self.lib = lib
        self.project = project
        self.root_uuid = root_uuid
        self.version = version
        self.global_names = global_names
        self.drive_power_nets = drive_power_nets
        self.power_sources: set[str] = set()
        self.pwr = 0
        self.flg = 0

    def page_doc(self, c: Circuit, groups: dict[str, list[Part]], refs: dict[int, str], sheet_uuid: str | None,
                 title: str, source: str) -> sexpr.SExpr:
        path = f"/{self.root_uuid}" + (f"/{sheet_uuid}" if sheet_uuid else "")
        frame = self.frames[id(c)]
        doc = make("kicad_sch", make("version", self.version), make("generator", "kicad_mcp"),
                   make("generator_version", "10.0"), make("uuid", sheet_uuid or self.root_uuid), frame.paper_node(),
                   make("title_block", make("title", title), make("comment", 1, f"Read from {source}")))
        body: list = []
        used: set[str] = set()

        def u(*parts):
            return uid("pdf", path, *parts)

        for a, b in c.wires:
            body.append(make("wire", _pts([frame.grid(a), frame.grid(b)]), _stroke(), make("uuid", u("w", a, b))))
        for p in sorted(set(c.junctions)):
            body.append(make("junction", make("at", *frame.grid(p)), make("diameter", 0), make("color", 0, 0, 0, 0),
                             make("uuid", u("j", p))))
        for p in sorted(set(c.no_connects)):
            body.append(make("no_connect", make("at", *frame.grid(p)), make("uuid", u("nc", p))))
        for a, b in c.buses:
            body.append(make("bus", _pts([frame.grid(a), frame.grid(b)]), _stroke(), make("uuid", u("bus", a, b))))
        for a, b in c.bus_entries:
            (x, y), (x2, y2) = frame.grid(a), frame.grid(b)
            body.append(make("bus_entry", make("at", x, y), make("size", round(x2 - x, 4), round(y2 - y, 4)), _stroke(),
                             make("uuid", u("entry", a, b))))
        for name, at, t in c.bus_names:
            angle = t.angle if t.angle in (0, 90) else 0
            body.append(make("label", name, make("at", *frame.grid(at), angle),
                             make("effects", _font_node(frame.size(t.size), t.paint), [Sym("justify"), Sym("left")]),
                             make("uuid", u("busname", name, at))))
        for part in c.parts:
            ref = refs[id(part)]
            base, unit = kicad_ref(ref)
            group = groups[base]
            name, anchors = self.lib.symbol(group, [self.frames[id(p)] for p in group], group[0].value)
            used.add(name)
            k = group.index(part)
            unit = k + 1
            body.append(self.instance(part, name, anchors[k], unit, base, frame, path))
        for n in c.names:
            if n.kind == "power":
                name = self.lib.power_symbol(n, frame)
                if self.drive_power_nets and n.name not in self.power_sources:
                    flag_name = self.lib.power_flag_symbol()
                    used.add(flag_name)
                    body.append(self.power_flag(n, flag_name, frame, path))
                    self.power_sources.add(n.name)
                used.add(name)
                body.append(self.power(n, name, frame, path))
            else:
                kind = "global_label" if n.kind == "port" or n.name in self.global_names else "label"
                at = frame.grid(n.at)
                angle = n.angle if n.angle in (0, 90, 180, 270) else 0
                just = {0: "left", 90: "left", 180: "right", 270: "right"}[angle]
                node = make(kind, n.name)
                if kind == "global_label":
                    node.append(make("shape", Sym("passive")))
                node.append(make("at", *at, angle))
                if kind == "global_label":
                    node.append(make("fields_autoplaced", Sym("yes")))
                size = frame.size(n.text.size) if n.text else STEP
                node.append(make("effects", _font_node(size, n.text.paint if n.text else None),
                                 [Sym("justify"), Sym(just)]))
                node.append(make("uuid", u("label", n.name, at)))
                body.append(node)
        for k, s in enumerate(c.graphics):
            body.append(make("polyline", _pts([frame.at(p) for p in s.points]),
                             make("stroke", make("width", 0), make("type", Sym("dash" if s.color == (0.0,) else "default"))),
                             make("uuid", u("g", k))))
        for k, t in enumerate(c.notes):
            body.append(_text_node("text", t, frame, u("t", k)))
        doc.append(self.lib.embedded(used))
        doc += body
        if sheet_uuid is None:
            doc.append(make("sheet_instances", make("path", "/", make("page", "1"))))
        return doc

    def instance(self, part: Part, name: str, anchor, unit: int, ref: str, frame: Frame, path: str) -> sexpr.SExpr:
        node = make("symbol", make("lib_id", self.lib.lib_id(name)), make("at", *anchor, 0), make("unit", unit),
                    make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")), make("on_board", Sym("yes")),
                    make("dnp", Sym("no")), make("uuid", uid("pdf", path, "sym", ref, unit)))
        hidden = make("effects", make("font", make("size", STEP, STEP)), make("hide", Sym("yes")))
        node.append(_text_node("Reference", part.ref_at, frame, "", ref) if part.ref_at
                    else make("property", "Reference", ref, make("at", *anchor, 0), hidden))
        value = part.value or name
        node.append(_text_node("Value", part.value_at, frame, "", value) if part.value_at
                    else make("property", "Value", value, make("at", *anchor, 0), hidden))
        for field, text in (("Footprint", part.footprint), ("Datasheet", "")):
            node.append(make("property", field, text, make("at", *anchor, 0), hidden))
        for field, text, shown in part.fields:
            node.append(_text_node(field, shown, frame, "", text) if shown
                        else make("property", field, text, make("at", *anchor, 0), hidden))
        for pin in part.pins:
            node.append(make("pin", pin.number, make("uuid", uid("pdf", path, "pin", ref, unit, pin.number))))
        node.append(make("instances", make("project", self.project,
                                           make("path", path, make("reference", ref), make("unit", unit)))))
        return node

    def power(self, n: NetName, name: str, frame: Frame, path: str) -> sexpr.SExpr:
        self.pwr += 1
        ref = f"#PWR{self.pwr:04d}"
        at = frame.grid(n.at)
        node = make("symbol", make("lib_id", self.lib.lib_id(name)), make("at", *at, 0), make("unit", 1),
                    make("exclude_from_sim", Sym("no")), make("in_bom", Sym("yes")), make("on_board", Sym("yes")),
                    make("dnp", Sym("no")), make("uuid", uid("pdf", path, "pwr", ref)))
        hidden = make("effects", make("font", make("size", STEP, STEP)), make("hide", Sym("yes")))
        node.append(make("property", "Reference", ref, make("at", *at, 0), hidden))
        node.append(_text_node("Value", n.text, frame, "", n.name) if n.text
                    else make("property", "Value", n.name, make("at", *at, 0), hidden))
        for field in ("Footprint", "Datasheet"):
            node.append(make("property", field, "", make("at", *at, 0), hidden))
        node.append(make("pin", "1", make("uuid", uid("pdf", path, "pwrpin", ref))))
        node.append(make("instances", make("project", self.project,
                                           make("path", path, make("reference", ref), make("unit", 1)))))
        return node

    def power_flag(self, n: NetName, name: str, frame: Frame, path: str) -> sexpr.SExpr:
        self.flg += 1
        ref = f"#FLG{self.flg:04d}"
        at = frame.grid(n.at)
        # the flag points away from the power symbol's drawing, so neither hides the other
        ys = [frame.at(p)[1] for s in n.art for p in s.points]
        angle = 180 if ys and sum(ys) / len(ys) < at[1] else 0
        value_at = (at[0], round(at[1] + (FLAG_TEXT if angle else -FLAG_TEXT), 4))
        node = make("symbol", make("lib_id", self.lib.lib_id(name)), make("at", *at, angle), make("unit", 1),
                    make("exclude_from_sim", Sym("no")), make("in_bom", Sym("no")), make("on_board", Sym("no")),
                    make("dnp", Sym("no")), make("uuid", uid("pdf", path, "flag", ref)))
        hidden = make("effects", make("font", make("size", STEP, STEP)), make("hide", Sym("yes")))
        node.append(make("property", "Reference", ref, make("at", *at, 0), hidden))
        node.append(make("property", "Value", "PWR_FLAG", make("at", *value_at, 0),
                         make("effects", make("font", make("size", STEP, STEP)))))
        for field in ("Footprint", "Datasheet"):
            node.append(make("property", field, "", make("at", *at, 0), hidden))
        node.append(make("pin", "1", make("uuid", uid("pdf", path, "flagpin", ref))))
        node.append(make("instances", make("project", self.project,
                                           make("path", path, make("reference", ref), make("unit", 1)))))
        return node


def designators(circuits: list[Circuit], taken=()) -> tuple[dict[int, str], dict[str, list[Part]], list[dict]]:
    """Final designators (a part the page left unnamed gets one), units grouped, and what was changed.

    `taken` are designators already used in the project the pages join: a part drawn with one of them
    moves to a new one, its units (U1A, U1B) together.
    """
    refs: dict[int, str] = {}
    groups: dict[str, list[Part]] = defaultdict(list)
    existing = {kicad_ref(r)[0] for r in taken if r and not r.startswith("#")}
    taken = {kicad_ref(p.ref)[0] for c in circuits for p in c.parts if p.ref} | existing
    changes = []
    counter = defaultdict(int)
    moved: dict[str, str] = {}

    def fresh(prefix: str) -> str:
        while True:
            counter[prefix] += 1
            new = f"{prefix}{900 + counter[prefix]}"
            if new not in taken:
                taken.add(new)
                return new

    # R32 and R32B with the same pin numbers are two parts, not two units of one
    plain = defaultdict(set)
    for c in circuits:
        for p in c.parts:
            if p.ref and kicad_ref(p.ref) == (p.ref, 1):
                plain[p.ref] |= {q.number for q in p.pins}
    used: set[tuple[str, int]] = set()

    for c in circuits:
        for p in c.parts:
            ref = p.ref
            if ref and UNIT not in ref and ref not in plain and \
                    plain[kicad_ref(ref)[0]] & {q.number for q in p.pins}:
                new, k = f"{ref}1", 1
                while new in taken:
                    k += 1
                    new = f"{ref}{k}"
                taken.add(new)
                changes.append({"was": ref, "now": new, "why": f"a part of its own beside {kicad_ref(ref)[0]}"})
                ref = new
            base = kicad_ref(ref)[0] if ref else ""
            if ref and base in existing:
                if base not in moved:
                    moved[base] = fresh(re.match(r"[A-Z]*", ref).group() or "U")
                    changes.append({"was": base, "now": moved[base], "why": "already in the project"})
                ref = moved[base] + ref[len(base):]
            if not ref or kicad_ref(ref) in used or (kicad_ref(ref)[0] in groups and kicad_ref(ref) == (ref, 1)):
                prefix = re.match(r"[A-Z]*", ref).group() if ref else ("U" if p.kind in ("box", "") else p.kind)
                new = fresh(prefix)
                changes.append({"was": ref or "(none)", "now": new, "why": "repeated" if ref else "no designator on the page"})
                ref = new
            used.add(kicad_ref(ref))
            refs[id(p)] = ref
            groups[kicad_ref(ref)[0]].append(p)
    for base, parts in groups.items():
        parts.sort(key=lambda p: kicad_ref(refs[id(p)])[1])
    return refs, dict(groups), changes


def pins_apart(circuits: list[Circuit], refs: dict[int, str], groups: dict[str, list[Part]],
               shared: set[str] | None) -> list[dict]:
    """Give each pad of a part drawn in several units one pin, and return what was changed.

    KiCad takes two pins of one number for one pad and keeps only one of their nets. Numbers this reader
    invented are made to differ; numbers the page prints in two units on different nets are the rows of
    a connector (X2A and X2C both have a pin 13) and get their unit's letter: A13, C13.
    """
    changes = []
    split = [g for g in groups.values() if len(g) > 1]
    for group in split:
        used = {q.number for p in group for q in p.pins if not q.invented}
        k = 1
        for q in (q for p in group for q in p.pins if q.invented):
            while f"X{k}" in used:
                k += 1
            q.number = f"X{k}"
            used.add(q.number)
    alone = {id(p): f"{i}" for i, p in enumerate(p for c in circuits for p in c.parts)}
    net_of = {pin: net for net, pins in recognise_netlist(circuits, alone, shared).items() for pin in pins}
    for group in split:
        nets = defaultdict(set)
        copies: Counter = Counter()
        for p in group:
            for q in p.pins:
                nets[q.number].add(net_of.get((alone[id(p)], q.number)))
                copies[q.number] += 1
        clash = {n for n, on in nets.items() if copies[n] > 1 and len(on) > 1}
        if not clash:
            continue
        rows = len(clash) > 0.3 * min(len(p.pins) for p in group) and len(clash) > 2     # all of them, not only the ones that clash
        taken = {q.number for p in group for q in p.pins}
        for p in group:
            unit = kicad_ref(refs[id(p)])[1]
            letter = "ABCDEFGHIJKLMNOPQRSTUVWXYZ"[(unit - 1) % 26]
            for q in p.pins:
                if (rows and not q.invented and q.number.isdigit()) or q.number in clash:
                    new = f"{letter}{q.number}"
                    while new in taken:
                        new = f"{letter}{new}"
                    taken.add(new)
                    q.number = new
        changes.append({"kind": "pin_numbers_repeated_between_units", "part": kicad_ref(refs[id(group[0])])[0],
                        "numbers": sorted(clash)[:20], "now": "with the unit's letter before them"})
    return changes
