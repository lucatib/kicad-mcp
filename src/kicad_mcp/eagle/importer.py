"""import_eagle: an Eagle schematic (.sch, binary or XML) and its board to one KiCad project, checked against Eagle's nets.

Eagle stores for every net the pins it joins, and for every device which pad each pin goes to: a netlist that
does not depend on the drawing. After writing the project, KiCad's netlist of it is compared with that one.
"""

from __future__ import annotations

import json
import math
import re
from collections import defaultdict
from pathlib import Path

from .. import board_import
from ..errors import KicadMcpError, ToolInputError
from ..pdf import netnames, target
from ..pdf.project import out_dir, place, write_project
from ..pdf.reader import Page, Stroke, Text
from ..pdf.recognise import Circuit, NetName, Part, Pin
from ..pdf.to_kicad import UNIT, designators, kicad_ref
from . import binary, xml
from . import board as eagle_board

GRID = 1.27
TOL = 0.02 * GRID
MARGIN = 12.7
KINDS = {"nc": "no_connect", "in": "input", "out": "output", "io": "bidirectional", "oc": "open_collector",
         "pwr": "power_in", "pas": "passive", "hiz": "tri_state", "sup": "power_in"}
CAPITAL = 0.72                    # pdf.to_kicad.Frame.size: a Text's size times this is KiCad's text height
P = tuple[float, float]


def convert(install, source: str | Path, output_dir: str | Path | None = None, project_name: str | None = None,
            overwrite: bool = False, mode: str = "auto", project: str | None = None,
            board: str | Path | bool | None = None) -> dict:
    src = Path(source).expanduser()
    if not src.is_file() or src.suffix.lower() != ".sch":
        raise ToolInputError(f"No Eagle schematic at {src}.", remedy="Pass the path of a .sch file.")
    reader = binary if binary.is_binary(src) else xml if xml.is_xml(src) else None
    if reader is None:
        raise ToolInputError(f"{src.name} is not an Eagle schematic: other programs use .sch too.",
                             remedy="If a PDF of the schematic exists, use import_pdf.")
    target.check(mode, project)
    brd = _board_file(src, board, adding=mode == "add" or bool(project))
    if mode == "new":
        out_dir(src, output_dir, project_name, overwrite)
    design = reader.read(src)
    circuits, expected = to_circuits(design)
    words = dict(source=src, overwrite=overwrite, net_scope="global", skipped=[], expected=expected,
                 extra={"eagle_version": design.version, "reader_warnings": design.warnings,
                        "limits": ["Buses are kept as drawing only: in Eagle too, nets connect by name.",
                                   "Rotated or mirrored parts get a library symbol of their own, drawn as they stand."]},
                 origin="an Eagle schematic",
                 check_note="KiCad's netlist of the written files against the nets, pins and pads stored in the "
                            "Eagle file.")
    no_footprints = "Footprints are not converted: Eagle's package name is in the Eagle_Package field."
    if brd is None:
        words["extra"]["limits"].insert(0, no_footprints)
        return place(install, circuits, mode=mode, project=project, output_dir=output_dir, project_name=project_name, **words)

    name, out = out_dir(src, output_dir, project_name, overwrite)
    out.mkdir(parents=True, exist_ok=True)
    try:
        made = eagle_board.convert(install, brd, out, name)
    except KicadMcpError as exc:
        if board is not None:                    # asked for, not just found there
            raise
        words["extra"]["limits"].insert(0, no_footprints)
        words["extra"]["board"] = {"source": str(brd), "error": str(exc), "aligned": False}
        return write_project(install, circuits, out=out, name=name, **words)
    now = _designators_now(design, circuits)
    on_board = {board_import.eagle_designator(name): ref for name, ref in now.items()}
    footprints = {on_board.get(ref, ref): fp for ref, fp in made.pop("footprint_of").items()}
    refs = designators(circuits)[0]
    for part in (p for c in circuits for p in c.parts):
        part.footprint = footprints.get(kicad_ref(refs[id(part)])[0], "")
    report = write_project(install, circuits, out=out, name=name, **words)
    unpackaged = {now[p.name] for p in design.parts if p.name in now and not _package(design, p)}
    pcb = Path(made["board"])
    linked = eagle_board.link(install, pcb, Path(report["schematic"]), on_board, unpackaged)
    report["board"] = {**made, "aligned": linked.pop("aligned") and made["aligned"] is not False,
                       "source_check": {k: made[k] for k in ("aligned", "check", "net_differences") if k in made},
                       "schematic_check": linked, "drc": board_import.drc(install, pcb)}
    for key in ("check", "net_differences"):
        report["board"].pop(key, None)
    report["schematic_aligned"] = report["aligned"]
    report["aligned"] = report["aligned"] and report["board"]["aligned"]
    Path(report["report_file"]).write_text(json.dumps({k: v for k, v in report.items() if k != "report_file"}, indent=2,
                                                      ensure_ascii=False), encoding="utf-8")
    return report


def _board_file(src: Path, board: str | Path | bool | None, adding: bool) -> Path | None:
    """The board to bring in: the one given, or the one beside the schematic; none when adding sheets to a project."""
    if isinstance(board, (str, Path)):
        brd = Path(board).expanduser()
        if not brd.is_file():
            raise ToolInputError(f"No Eagle board at {brd}.", remedy="Pass the .brd file, or board=False.")
        if adding:
            raise ToolInputError("A board comes with a project of its own, not into an existing one.",
                                 remedy="Pass mode='new', or board=False.")
        return brd
    return None if adding or board is False else eagle_board.beside(src)


def _package(design: binary.Schematic, part: binary.PartRec) -> int:
    variants = design.libraries[part.library - 1].devices[part.device - 1].variants
    return variants[part.variant - 1].package if 0 < part.variant <= len(variants) else 0


def _designators_now(design: binary.Schematic, circuits: list[Circuit]) -> dict[str, str]:
    """Eagle's designator -> the one the written schematic has."""
    refs = designators(circuits)[0]
    final = {kicad_ref(p.ref)[0]: kicad_ref(refs[id(p)])[0] for c in circuits for p in c.parts}
    first = _references(design, [])
    return {p.name: final[kicad_ref(first[id(p)])[0]] for p in design.parts if kicad_ref(first[id(p)])[0] in final}


class _Place:
    """Library coordinates of a placed gate to the page: mirrored, turned, moved, and y pointing down."""

    def __init__(self, at: P, angle: int, mirror: bool, height: float, x0: float):
        self.at, self.mirror, self.angle, self.h, self.x0 = at, mirror, angle, height, x0
        a = math.radians(angle)
        self.c, self.s = round(math.cos(a)), round(math.sin(a))

    def __call__(self, p: P) -> P:
        x, y = (-p[0] if self.mirror else p[0]), p[1]
        return (round(self.at[0] + x * self.c - y * self.s - self.x0, 4),
                round(self.h - (self.at[1] + x * self.s + y * self.c), 4))


def _text(text: str, at: P, size: float, angle: int, mirror: bool) -> Text:
    """Eagle keeps text readable: one turned half way, or mirrored, is written back from its far end."""
    size = max(size, 0.8) / CAPITAL
    length = len(text) * size * 0.6
    back = (angle in (180, 270)) != mirror
    angle = 90 if angle in (90, 270) else 0
    x, y = at
    if back:
        x, y = (x, y + length) if angle else (x - length, y)
    return Text(text, x, y, angle, size, length)


def _references(design: binary.Schematic, warnings: list[dict]) -> dict[int, str]:
    """KiCad designators by id() of the part: they must end in a digit, Eagle's need not."""
    names = {p.name for p in design.parts}
    out = {}
    for p in design.parts:
        ref = re.sub(r"[^A-Za-z0-9_$+\-]", "_", p.name) or "U"
        if not ref[-1].isdigit():
            k = 1
            while f"{ref}{k}" in names:
                k += 1
            names.add(f"{ref}{k}")
            ref = f"{ref}{k}"
        if ref != p.name:
            warnings.append({"kind": "designator_changed", "was": p.name, "now": ref})
        out[id(p)] = ref
    return out


def to_circuits(design: binary.Schematic) -> tuple[list[Circuit], dict[str, set[tuple[str, str]]]]:
    """The sheets as recognised pages, and Eagle's netlist: net -> {(designator, pad)}."""
    first_warnings: list[dict] = []
    refs = _references(design, first_warnings)
    expected: dict[str, set[tuple[str, str]]] = defaultdict(set)
    segments = defaultdict(int)
    for sheet in design.sheets:
        for net in sheet.nets:
            segments[net.name] += len(net.segments)
    circuits = []
    for number, sheet in enumerate(design.sheets, 1):
        circuits.append(_Sheet(design, sheet, number, refs, expected, segments).circuit)
    circuits[0].warnings[:0] = first_warnings
    return circuits, {n: pins for n, pins in expected.items() if pins}


class _Sheet:
    def __init__(self, design, sheet, number, refs, expected, segments):
        self.design, self.sheet, self.number = design, sheet, number
        self.refs, self.expected, self.segments = refs, expected, segments
        self.names: list[NetName] = []
        self.supplied: set[tuple[int, int]] = set()              # (id(part), gate) written as a power symbol
        here = [(p, i) for p in design.parts for i in p.instances if i.sheet == number]
        self.net_of = {(id(p), g, n): (net.name, k) for net in sheet.nets for k, s in enumerate(net.segments)
                       for p, g, n in s.pins}
        pts = [q for net in [*sheet.nets, *sheet.buses] for s in net.segments for w in s.wires for q in w]
        pts += [q for s in sheet.shapes for q in s.points] + [t.at for t in sheet.texts]
        for p, i in here:
            put = _Place(i.at, i.angle, i.mirror, 0, 0)
            sym = self._symbol(p, i.gate)
            pts += [(x, -y) for x, y in map(put, [q for s in sym.shapes for q in s.points] + [q.at for q in sym.pins])]
        xs, ys = [q[0] for q in pts] or [0], [q[1] for q in pts] or [0]
        self.x0 = math.floor((min(xs) - MARGIN) / GRID) * GRID
        self.h = math.ceil((max(ys) + MARGIN) / GRID) * GRID
        page = Page(number, max(xs) - self.x0 + MARGIN, self.h - min(ys) + MARGIN)
        self.circuit = c = Circuit(page, GRID)
        for p, i in here:
            self._instance(p, i)
        self._unplaced(here)
        for k, net in enumerate(sheet.nets):
            for s in net.segments:
                self._segment(k, net, s)
        c.graphics += [self._stroke(s, self._sheet_point) for s in sheet.shapes]
        c.graphics += [Stroke([self._sheet_point(a), self._sheet_point(b)], 0.6) for bus in sheet.buses
                       for s in bus.segments for a, b in s.wires]
        c.notes += [_text(t.text, self._sheet_point(t.at), t.size, t.angle, t.mirror) for t in sheet.texts
                    if t.text and not t.text.startswith(">")]
        c.notes += [_text(b.name, self._sheet_point(t.at), t.size, t.angle, t.mirror) for b in sheet.buses
                    for s in b.segments for t in s.labels]
        c.names += self.names

    def _sheet_point(self, p: P) -> P:
        return round(p[0] - self.x0, 4), round(self.h - p[1], 4)

    def _device(self, p):
        return self.design.libraries[p.library - 1].devices[p.device - 1]

    def _symbol(self, p, gate: int):
        return self.design.libraries[p.library - 1].symbols[self._device(p).gates[gate - 1].symbol - 1]

    def _variant(self, p):
        variants = self._device(p).variants
        return variants[p.variant - 1] if 0 < p.variant <= len(variants) else None

    @staticmethod
    def _stroke(s, put) -> Stroke:
        return Stroke([put(q) for q in s.points], s.width or 0.15, filled=s.kind in ("rect", "polygon"),
                      stroked=s.kind not in ("rect", "polygon"), curved=s.kind in ("arc", "circle"))

    def _instance(self, p, i) -> None:
        put = _Place(i.at, i.angle, i.mirror, self.h, self.x0)
        sym, variant = self._symbol(p, i.gate), self._variant(p)
        art = [self._stroke(s, put) for s in sym.shapes]
        boxed = variant is not None and variant.package
        c = self.circuit

        def shown(t):                          # a library text where the placed gate shows it
            return put(t.at), t.size, (i.angle + (-t.angle if i.mirror else t.angle)) % 360, i.mirror != t.mirror

        own = [_text(t.text, *shown(t)) for t in sym.texts if t.text and not t.text.startswith(">")]
        spots = {}
        for t in sym.texts:
            if t.text.upper() in (">NAME", ">VALUE"):
                spots[t.text.upper()[1:].lower()] = shown(t)
        if i.smashed:
            spots = {t.kind: (self._sheet_point(t.at), t.size, t.angle, t.mirror) for t in i.texts}
        value = p.value or ("" if not boxed else self._device(p).name)
        if not sym.pins:                       # a frame, a logo: drawing only
            if boxed:
                c.warnings.append({"kind": "no_pins", "ref": self.refs[id(p)]})
            c.graphics += art
            c.notes += own
            return
        if not boxed and len(sym.pins) == 1 and sym.pins[0].direction == "sup":
            net = self.net_of.get((id(p), i.gate, 1))
            name = net[0] if net else sym.pins[0].name
            at = spots.get("value")
            self.names.append(NetName(name, put(sym.pins[0].at), "power", art=art,
                                      text=_text(name, *at) if at else None))
            self.supplied.add((id(p), i.gate))
            return
        gates = [g for g in range(1, len(self._device(p).gates) + 1) if self._symbol(p, g).pins]
        ref = self.refs[id(p)]
        part = Part(art, ref=ref if len(gates) == 1 else f"{ref}{UNIT}{gates.index(i.gate) + 1}", value=value,
                    ref_at=_text(p.name, *spots["name"]) if "name" in spots else None,
                    value_at=_text(value, *spots["value"]) if "value" in spots and value else None)
        part.numbered = any(q.visible & 1 for q in sym.pins)
        lib = self.design.libraries[p.library - 1]
        part.fields = [("Eagle_Device", f"{lib.name}:{self._device(p).name}", None)]
        if boxed:
            part.fields.append(("Eagle_Package", lib.packages[variant.package - 1].name, None))
        for n, q in enumerate(sym.pins, 1):
            a = math.radians(q.angle)
            end = (q.at[0] + q.length * math.cos(a), q.at[1] + q.length * math.sin(a))
            for pad in self._pads(p, i.gate, n):
                part.pins.append(Pin(put(q.at), put(end), pad, q.name.split("@")[0] if q.visible & 2 else "",
                                     KINDS[q.direction]))
        c.parts.append(part)
        c.notes += own

    def _pads(self, p, gate: int, pin: int) -> list[str]:
        variant = self._variant(p)
        pads = variant.pads.get((gate, pin)) if variant else None
        return pads or [self._symbol(p, gate).pins[pin - 1].name or str(pin)]

    def _unplaced(self, here) -> None:
        """Supply gates nobody placed still connect in Eagle, each pin to the net of its name: draw them."""
        x = 0
        for p in {id(p): p for p, _ in here}.values():
            if min(i.sheet for i in p.instances) != self.number:
                continue
            placed = {i.gate for i in p.instances}
            for g in range(1, len(self._device(p).gates) + 1):
                sym = self._symbol(p, g)
                if g in placed or not sym.pins:
                    continue
                if not all(q.direction == "pwr" for q in sym.pins):
                    self.circuit.warnings.append({"kind": "gate_not_placed", "ref": self.refs[id(p)],
                                                  "gate": self._device(p).gates[g - 1].name})
                    continue
                at = (self.x0 + 25.4 + x, math.floor((self.h - self.circuit.page.height) / GRID) * GRID - 25.4)
                x += 38.1
                i = binary.Instance(g, at, 0, False, False, sheet=self.number)
                self._instance(p, i)
                put = _Place(at, 0, False, self.h, self.x0)
                for n, q in enumerate(sym.pins, 1):
                    name = q.name.split("@")[0]
                    self.names.append(NetName(name, put(q.at), "power"))
                    self.expected[name] |= {(self.refs[id(p)], pad) for pad in self._pads(p, g, n)}
        if x:
            self.circuit.page.height += 63.5
            self.circuit.page.width = max(self.circuit.page.width, x + 50.8)

    def _pin_at(self, p, gate: int, pin: int) -> P | None:
        i = next((i for i in p.instances if i.gate == gate and i.sheet == self.number), None)
        return _Place(i.at, i.angle, i.mirror, self.h, self.x0)(self._symbol(p, gate).pins[pin - 1].at) if i else None

    def _segment(self, index: int, net, s) -> None:
        c = self.circuit
        wires = [(self._sheet_point(a), self._sheet_point(b)) for a, b in s.wires if a != b]
        pins = []
        for p, g, n in s.pins:
            at = self._pin_at(p, g, n)
            if at is None:
                c.warnings.append({"kind": "pin_of_an_unplaced_gate", "ref": self.refs[id(p)], "net": net.name})
                continue
            pins.append(at)
            if (id(p), g) not in self.supplied:
                self.expected[net.name] |= {(self.refs[id(p)], pad) for pad in self._pads(p, g, n)}
        c.wires += wires
        c.junctions += sorted({self._sheet_point(q) for q in s.junctions} | netnames.dots(wires, pins, TOL))
        others = [(self._sheet_point(a), self._sheet_point(b)) for k, net in enumerate(self.sheet.nets) if k != index
                  for s in net.segments for a, b in s.wires]

        def label(at, wires, pins, size=None):
            # an open wire end is where KiCad's ERC wants the name; its text runs back over the wire
            end = netnames.open_end(wires, [*pins, *named], at, others, TOL)
            at = end or netnames.free_point(wires, pins, at, others, GRID)
            if at not in named:
                named.add(at)
                self.names.append(NetName(net.name, at, "label", (netnames.outward(at, wires) + (180 if end else 0)) % 360,
                                          text=_text(net.name, at, size, 0, False) if size else None))

        named = {n.at for n in self.names if n.kind == "power" and n.name == net.name and n.at in pins}
        if wires or pins:
            for t in s.labels:
                label(self._sheet_point(t.at), wires, pins, t.size)
        parts = netnames.pieces(wires, pins, TOL)
        for piece in parts:                      # what the drawing leaves apart, or unnamed, gets the net's name
            if any(netnames.has(piece, q, TOL) for q in named):
                continue
            if net.name.startswith("N$") and self.segments[net.name] == 1 and len(parts) == 1:
                continue
            label((piece[1] or [piece[0][0][0]])[0], *piece)
