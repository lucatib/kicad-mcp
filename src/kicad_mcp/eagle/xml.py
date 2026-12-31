"""Read an Eagle XML schematic (.sch, Eagle 6 and later) into the model of the binary ones (binary.Schematic)."""

from __future__ import annotations

import math
import re
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

from . import binary
from .binary import EagleError, Label, Shape

P = tuple[float, float]
LENGTHS = dict(zip(("point", "short", "middle", "long"), binary.LENGTHS))
VISIBLE = {"off": 0, "pad": 1, "pin": 2, "both": 3}


def is_xml(path: Path) -> bool:
    with path.open("rb") as fh:
        return b"<eagle" in fh.read(2000)


def read(path: str | Path) -> binary.Schematic:
    path = Path(path)
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise EagleError(f"{path.name} is damaged: {exc}.") from exc
    sch = root.find("./drawing/schematic")
    if sch is None:
        raise EagleError(f"{path.name} holds no schematic (an Eagle board or library?).", remedy="Pass the .sch file.")
    if sch.find(".//moduleinst") is not None:
        raise EagleError(f"{path.name} uses Eagle's modules (hierarchical blocks), which this reader does not know.",
                         remedy="Import a PDF of it with import_pdf; import_board converts its board.")
    try:
        return _Reader(sch).schematic(root.get("version", "6 or later"))
    except KeyError as exc:
        raise EagleError(f"{path.name} is damaged: it names {exc} and does not hold it.") from exc
    except (TypeError, ValueError) as exc:
        raise EagleError(f"{path.name} is damaged: a value is missing or not a number ({exc}).") from exc


def _xy(e, x: str = "x", y: str = "y") -> P:
    return float(e.get(x)), float(e.get(y))


def _turn(e) -> tuple[float, bool]:
    """The degrees and the mirroring of a rot attribute: R90, MR270, SR0."""
    m = re.fullmatch(r"S?(M?)S?R([\d.]+)", e.get("rot") or "R0")
    if not m:
        raise ValueError(f"rot {e.get('rot')!r}")
    return float(m[2]) % 360, bool(m[1])


def _quarter(degrees: float) -> int:
    return round(degrees / 90) % 4 * 90


def _curve(a: P, b: P, degrees: float) -> list[P]:
    """The arc from a to b that turns by `degrees`, counterclockwise when positive, as points."""
    chord = math.dist(a, b)
    if not degrees or chord < 1e-6:
        return [a, b]
    off = 0.5 / math.tan(math.radians(degrees) / 2)
    cx = (a[0] + b[0]) / 2 - (b[1] - a[1]) * off
    cy = (a[1] + b[1]) / 2 + (b[0] - a[0]) * off
    r, start = math.dist(a, (cx, cy)), math.atan2(a[1] - cy, a[0] - cx)
    n = max(4, int(abs(degrees) / 15))
    return [a, *((round(cx + r * math.cos(t), 4), round(cy + r * math.sin(t), 4))
                 for t in (start + math.radians(degrees) * k / n for k in range(1, n))), b]


def _aligned(e, text: str, at: P, size: float, angle: int) -> P:
    """Where a text's bottom left corner is: Eagle can also place it by its middle, its right or its top."""
    align = e.get("align", "bottom-left")
    if align == "bottom-left" or text.startswith(">"):
        return at
    length = len(text) * size * 0.83
    dx = 0 if "left" in align else length if "right" in align else length / 2
    dy = 0 if "bottom" in align else size if "top" in align else size / 2
    a = math.radians(angle)
    return at[0] - dx * math.cos(a) + dy * math.sin(a), at[1] - dx * math.sin(a) - dy * math.cos(a)


class _Reader:
    def __init__(self, sch):
        self.sch = sch
        self.unknown: dict[str, int] = defaultdict(int)

    def label(self, e, kind: str, text: str = "") -> Label:
        degrees, mirror = _turn(e)
        angle, size = _quarter(degrees), float(e.get("size"))
        return Label(kind, int(e.get("layer")), _aligned(e, text, _xy(e), size, angle), size, angle, mirror, text)

    def drawing(self, parent, shapes: list, texts: list) -> None:
        for e in parent if parent is not None else ():
            layer = int(e.get("layer") or 0)
            width = float(e.get("width") or 0)
            if e.tag == "wire":
                turn = float(e.get("curve") or 0)
                shapes.append(Shape("arc" if turn else "line", layer, _curve(_xy(e, "x1", "y1"), _xy(e, "x2", "y2"), turn), width))
            elif e.tag == "circle":
                (x, y), r = _xy(e), float(e.get("radius"))
                shapes.append(Shape("circle", layer, [(round(x + r * math.cos(k * math.pi / 12), 4),
                                                       round(y + r * math.sin(k * math.pi / 12), 4)) for k in range(25)], width))
            elif e.tag in ("rectangle", "frame"):
                (x1, y1), (x2, y2) = _xy(e, "x1", "y1"), _xy(e, "x2", "y2")
                cx, cy, a = (x1 + x2) / 2, (y1 + y2) / 2, math.radians(_turn(e)[0])
                pts = [(round(cx + (x - cx) * math.cos(a) - (y - cy) * math.sin(a), 4),
                        round(cy + (x - cx) * math.sin(a) + (y - cy) * math.cos(a), 4))
                       for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1))]
                shapes.append(Shape("rect" if e.tag == "rectangle" else "line", layer, pts))
            elif e.tag == "polygon":
                corners = e.findall("vertex")
                pts = [q for a, b in zip(corners, corners[1:] + corners[:1])
                       for q in _curve(_xy(a), _xy(b), float(a.get("curve") or 0))[:-1]]
                if pts:
                    shapes.append(Shape("polygon", layer, [*pts, pts[0]], width))
            elif e.tag == "text":
                texts.append(self.label(e, "text", e.text or ""))
            elif e.tag not in ("pin", "description"):
                self.unknown[e.tag] += 1

    def library(self, e) -> binary.EagleLibrary:
        lib = binary.EagleLibrary(e.get("name", ""))
        for s in e.findall("./symbols/symbol"):
            sym = binary.Symbol(s.get("name"))
            self.drawing(s, sym.shapes, sym.texts)
            for p in s.findall("pin"):
                sym.pins.append(binary.SymPin(p.get("name"), _xy(p), LENGTHS[p.get("length", "long")], _quarter(_turn(p)[0]),
                                              p.get("direction", "io"), VISIBLE[p.get("visible", "both")]))
            lib.symbols.append(sym)
        for p in e.findall("./packages/package"):
            lib.packages.append(binary.Package(p.get("name"), [q.get("name") for q in p if q.tag in ("pad", "smd")]))
        symbols = {s.name: k for k, s in enumerate(lib.symbols, 1)}
        packages = {p.name: k for k, p in enumerate(lib.packages, 1)}
        for d in e.findall("./devicesets/deviceset"):
            dev = binary.Device(d.get("name"), d.get("prefix", ""))
            dev.gates = [binary.Gate(g.get("name"), symbols[g.get("symbol")], 0) for g in d.findall("./gates/gate")]
            pins = {(g.name, q.name): (k, n) for k, g in enumerate(dev.gates, 1)
                    for n, q in enumerate(lib.symbols[g.symbol - 1].pins, 1)}
            for v in d.findall("./devices/device"):
                var = binary.Variant(v.get("name", ""), packages[v.get("package")] if v.get("package") else 0)
                for c in v.findall("./connects/connect"):
                    var.pads.setdefault(pins[c.get("gate"), c.get("pin")], []).extend(c.get("pad", "").split())
                dev.variants.append(var)
            lib.devices.append(dev)
        return lib

    def schematic(self, version: str) -> binary.Schematic:
        self.libraries, where = [], {}
        for k, e in enumerate(self.sch.findall("./libraries/library"), 1):
            self.libraries.append(self.library(e))
            where[e.get("name"), e.get("urn")] = k
            where.setdefault((e.get("name"), None), k)
        parts: dict[str, binary.PartRec] = {}
        for e in self.sch.findall("./parts/part"):
            key = (e.get("library"), e.get("library_urn"))
            lib = where[key if key in where else (key[0], None)]
            devices = self.libraries[lib - 1].devices
            dev = {d.name: k for k, d in enumerate(devices, 1)}[e.get("deviceset")]
            variant = {v.name: k for k, v in enumerate(devices[dev - 1].variants, 1)}[e.get("device", "")]
            value = e.get("value")
            if value is None and devices[dev - 1].variants[variant - 1].package:
                # Eagle shows the device's full name: * stands for the technology, ? for the variant
                name, short = e.get("deviceset"), e.get("device", "")
                value = (name if "?" in name else name + "?").replace("?", short).replace("*", e.get("technology", ""))
            parts[e.get("name")] = binary.PartRec(e.get("name"), value or "", lib, dev, variant)
        sheets = [self.sheet(e, k, parts) for k, e in enumerate(self.sch.findall("./sheets/sheet"), 1)]
        if not sheets:
            raise EagleError("The schematic has no sheets.")
        out = binary.Schematic(version, self.libraries, list(parts.values()), sheets)
        self._mirrored(out)
        if self.unknown:
            out.warnings.append({"kind": "elements_not_understood", "types": dict(self.unknown)})
        return out

    def _device(self, part) -> binary.Device:
        return self.libraries[part.library - 1].devices[part.device - 1]

    def _symbol(self, part, gate: int) -> binary.Symbol:
        return self.libraries[part.library - 1].symbols[self._device(part).gates[gate - 1].symbol - 1]

    def _gate(self, part, name: str) -> int:
        return {g.name: k for k, g in enumerate(self._device(part).gates, 1)}[name]

    def sheet(self, e, number: int, parts: dict) -> binary.Sheet:
        out = binary.Sheet()
        self.drawing(e.find("plain"), out.shapes, out.texts)
        for i in e.findall("./instances/instance"):
            part = parts[i.get("part")]
            degrees, mirror = _turn(i)
            place = binary.Instance(self._gate(part, i.get("gate")), _xy(i), _quarter(degrees), mirror,
                                    i.get("smashed") == "yes", sheet=number)
            for a in i.findall("attribute"):
                if a.get("name") in ("NAME", "VALUE") and a.get("display") != "off" and a.get("x") and a.get("size"):
                    place.texts.append(self.label(a, a.get("name").lower()))
            part.instances.append(place)
        for tag, nets in (("busses/bus", out.buses), ("nets/net", out.nets)):
            for n in e.findall(tag):
                net = binary.Net(n.get("name"))
                for s in n.findall("segment"):
                    seg = binary.Segment([(_xy(w, "x1", "y1"), _xy(w, "x2", "y2")) for w in s.findall("wire")],
                                         [_xy(j) for j in s.findall("junction")],
                                         [self.label(t, "label") for t in s.findall("label")])
                    for r in s.findall("pinref"):
                        part = parts[r.get("part")]
                        gate = self._gate(part, r.get("gate"))
                        pin = {q.name: k for k, q in enumerate(self._symbol(part, gate).pins, 1)}[r.get("pin")]
                        seg.pins.append((part, gate, pin))
                    net.segments.append(seg)
                nets.append(net)
        return out

    def _mirrored(self, design: binary.Schematic) -> None:
        """MR90 turns the part and then mirrors it; the model mirrors first, which is a turn the other way.

        The wires tell whether that holds: they end on the pins. Should more of them do so with the turn taken as
        it is written, it is left so."""
        sideways = [i for p in design.parts for i in p.instances if i.mirror and i.angle in (90, 270)]
        if not sideways:
            return
        as_written = self._pins_met(design, sideways)
        for i in sideways:
            i.angle = 360 - i.angle
        if self._pins_met(design, sideways) < as_written:
            for i in sideways:
                i.angle = 360 - i.angle
            return
        for t in [t for p in design.parts for i in p.instances for t in i.texts] + [t for s in design.sheets for t in s.texts]:
            if t.mirror and t.angle in (90, 270):
                t.angle = 360 - t.angle

    def _pins_met(self, design, placed: list) -> int:
        from .importer import _Place

        chosen = {id(i) for i in placed}
        met = 0
        for number, sheet in enumerate(design.sheets, 1):
            for net in sheet.nets:
                for seg in net.segments:
                    ends = {(round(x, 2), round(y, 2)) for w in seg.wires for x, y in w}
                    for part, gate, pin in seg.pins:
                        for i in part.instances:
                            if id(i) in chosen and i.gate == gate and i.sheet == number:
                                x, y = _Place(i.at, i.angle, i.mirror, 0, 0)(self._symbol(part, gate).pins[pin - 1].at)
                                met += (round(x, 2), round(-y, 2)) in ends
        return met
