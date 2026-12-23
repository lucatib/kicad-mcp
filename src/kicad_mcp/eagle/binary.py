"""Read an Eagle binary schematic (.sch, Eagle 3 to 5): a flat list of 24-byte records, then a string table.

The first byte of a record is its type. Container records say how many of the records after them are
theirs, so the list is a tree: libraries (device sets, symbols, packages), then sheets (parts, buses,
nets). A name that does not fit its field is stored as 0x7F and the address it had in memory; the
strings follow the records in address order of their use, so they are handed out in that order and the
addresses check it.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import ToolInputError

REC = 24
UNIT = 1e-4                       # mm: coordinates are in tenths of a micrometre
STRINGS = b"\x13\x12\x99\x19"
DIRECTIONS = ("nc", "in", "out", "io", "oc", "pwr", "pas", "hiz", "sup")
LENGTHS = (0.0, 2.54, 5.08, 7.62)


class EagleError(ToolInputError):
    """The file is not an Eagle binary schematic, or holds something this reader does not know."""


@dataclass
class Shape:
    kind: str                     # line, arc, circle, rect
    layer: int
    points: list[tuple[float, float]]
    width: float = 0.0


@dataclass
class Label:
    kind: str                     # text, label, name, value
    layer: int
    at: tuple[float, float]
    size: float
    angle: int
    mirror: bool
    text: str = ""


@dataclass
class SymPin:
    name: str
    at: tuple[float, float]
    length: float
    angle: int
    direction: str
    visible: int                  # bit 0 the pad's number, bit 1 the pin's name


@dataclass
class Symbol:
    name: str
    shapes: list[Shape] = field(default_factory=list)
    texts: list[Label] = field(default_factory=list)
    pins: list[SymPin] = field(default_factory=list)


@dataclass
class Gate:
    name: str
    symbol: int                   # from 1, in its library
    add: int


@dataclass
class Variant:
    name: str
    package: int                  # from 1, in its library; 0 for none
    pads: dict[tuple[int, int], list[str]] = field(default_factory=dict)     # (gate, pin), from 1: its pads
    raw: bytes = b""


@dataclass
class Device:
    name: str
    prefix: str
    gates: list[Gate] = field(default_factory=list)
    variants: list[Variant] = field(default_factory=list)


@dataclass
class Package:
    name: str
    pads: list[str] = field(default_factory=list)


@dataclass
class EagleLibrary:
    name: str
    devices: list[Device] = field(default_factory=list)
    symbols: list[Symbol] = field(default_factory=list)
    packages: list[Package] = field(default_factory=list)


@dataclass
class Instance:
    gate: int                     # from 1, in its device
    at: tuple[float, float]
    angle: int
    mirror: bool
    smashed: bool
    texts: list[Label] = field(default_factory=list)
    sheet: int = 0


@dataclass
class PartRec:
    name: str
    value: str
    library: int                  # from 1
    device: int                   # from 1
    variant: int                  # from 1
    instances: list[Instance] = field(default_factory=list)


@dataclass
class Segment:
    wires: list[tuple[tuple[float, float], tuple[float, float]]] = field(default_factory=list)
    junctions: list[tuple[float, float]] = field(default_factory=list)
    labels: list[Label] = field(default_factory=list)
    pins: list[tuple[PartRec, int, int]] = field(default_factory=list)    # part, its gate and the gate's pin, from 1


@dataclass
class Net:
    name: str
    segments: list[Segment] = field(default_factory=list)


@dataclass
class Sheet:
    shapes: list[Shape] = field(default_factory=list)
    texts: list[Label] = field(default_factory=list)
    nets: list[Net] = field(default_factory=list)
    buses: list[Net] = field(default_factory=list)


@dataclass
class Schematic:
    version: str
    libraries: list[EagleLibrary]
    parts: list[PartRec]
    sheets: list[Sheet]
    warnings: list[dict] = field(default_factory=list)


def is_binary(path: Path) -> bool:
    with path.open("rb") as fh:
        head = fh.read(REC + 1)
    return len(head) == REC + 1 and head[0] == 0x10 and head[1] in (0x00, 0x80) and head[REC] in (0x11, 0x12)


# where each record keeps text: (offset, length), in the order the strings were stored
_TEXT = {0x15: [(16, 8)], 0x17: [(16, 8)], 0x18: [(16, 8)], 0x19: [(16, 8)], 0x1D: [(16, 8)], 0x1E: [(13, 5), (18, 6)],
         0x1F: [(16, 8)], 0x2A: [(19, 5)], 0x2B: [(19, 5)], 0x2C: [(14, 10)], 0x2D: [(16, 8)],
         0x31: [(18, 6)], 0x36: [(6, 13), (19, 5)], 0x37: [(8, 5), (13, 5), (18, 6)], 0x38: [(11, 5), (16, 8)], 0x3A: [(4, 20)]}


class _Reader:
    def __init__(self, data: bytes):
        self.b = data
        end = -1
        for at in range(0, len(data) - 8, REC):
            if data[at:at + 4] == STRINGS:
                end = at
                break
        if end < 0:
            raise EagleError("No string table: the file is cut short or not an Eagle binary file.")
        self.n = end // REC
        size = struct.unpack_from("<I", data, end + 4)[0]
        table = data[end + 8:end + 8 + size]
        if len(table) != size:
            raise EagleError("The string table is cut short.")
        self.strings: dict[int, str] = {}
        self._strings(table)

    def rec(self, k: int) -> bytes:
        if k >= self.n:
            raise EagleError("The file ends before its records do: it is cut short or damaged.")
        return self.b[k * REC:k * REC + REC]

    def _strings(self, table: bytes) -> None:
        """Each long name's text by its address. The table keeps them in address runs, in order of first use."""
        order, seen = [], set()
        for k in range(self.n):
            r = self.rec(k)
            refs = [struct.unpack_from("<I", r, o + 1)[0] for o, _ in _TEXT.get(r[0], ()) if r[o] == 0x7F]
            order += [a for a in sorted(refs) if a and a not in seen and not seen.add(a)]
        texts = table.split(b"\0")
        if len(texts) < len(order):
            raise EagleError(f"{len(order)} long names but {len(texts)} strings: a record type is not understood.")
        next_to = sum(1 for k in range(len(order) - 1) if order[k + 1] - order[k] == len(texts[k]) + 1)
        apart = sum(1 for k in range(len(order) - 1) if 0 < order[k + 1] - order[k] <= len(texts[k]))
        if apart > max(2, next_to // 50):
            raise EagleError("The long names do not fall where their addresses say: this file cannot be read safely.")
        self.strings = {a: s.decode("cp1252", "replace") for a, s in zip(order, texts)}

    def text(self, r: bytes, which: int = 0) -> str:
        o, n = _TEXT[r[0]][which]
        if r[o] == 0x7F:
            return self.strings.get(struct.unpack_from("<I", r, o + 1)[0], "")
        return r[o:o + n].split(b"\0")[0].decode("cp1252", "replace")


def _xy(r: bytes, at: int = 4) -> tuple[float, float]:
    x, y = struct.unpack_from("<ii", r, at)
    return round(x * UNIT, 4), round(y * UNIT, 4)


def _u16(r: bytes, at: int) -> int:
    return struct.unpack_from("<H", r, at)[0]


def _u32(r: bytes, at: int) -> int:
    return struct.unpack_from("<I", r, at)[0]


def _s24(b: bytes) -> int:
    v = int.from_bytes(b, "little")
    return v - (1 << 24) if v & 0x800000 else v


def _arc(r: bytes) -> list[tuple[float, float]]:
    """A 0x22 record that is an arc: its ends in 24 bits, one centre coordinate in the four bytes left over."""
    x1, y1, x2, y2 = (_s24(r[o:o + 3]) * UNIT for o in (4, 8, 12, 16))
    c = _s24(bytes((r[7], r[11], r[15]))) * UNIT
    if math.dist((x1, y1), (x2, y2)) < 1e-6:
        return [(x1, y1), (x2, y2)]
    if abs(x2 - x1) < abs(y2 - y1):          # the centre lies on the chord's bisector: one coordinate gives the other
        cx = c
        cy = (y1 + y2) / 2 + ((x1 + x2) / 2 - cx) * (x2 - x1) / (y2 - y1)
    else:
        cy = c
        cx = (x1 + x2) / 2 + ((y1 + y2) / 2 - cy) * (y2 - y1) / (x2 - x1)
    a, b, rad = math.atan2(y1 - cy, x1 - cx), math.atan2(y2 - cy, x2 - cx), math.dist((x1, y1), (cx, cy))
    if r[19] & 0x20:                         # drawn clockwise
        a, b = b, a
    if b <= a:
        b += 2 * math.pi
    n = max(4, int((b - a) / (math.pi / 12)))
    return [(round(cx + rad * math.cos(a + (b - a) * k / n), 4), round(cy + rad * math.sin(a + (b - a) * k / n), 4))
            for k in range(n + 1)]


def _shape(r: bytes) -> Shape | None:
    kind, layer = r[0], r[3]
    if kind == 0x22:
        width = _u16(r, 20) * 2 * UNIT
        if r[23] == 0:
            return Shape("line", layer, [_xy(r), _xy(r, 12)], width)
        if r[23] == 0x81:
            return Shape("arc", layer, _arc(r), width)
        return Shape("line", layer, [_xy(r), _xy(r, 12)], width)
    if kind == 0x25:
        (x, y), rad = _xy(r), _u32(r, 12) * UNIT
        return Shape("circle", layer, [(round(x + rad * math.cos(k * math.pi / 12), 4),
                                        round(y + rad * math.sin(k * math.pi / 12), 4)) for k in range(25)],
                     _u16(r, 20) * 2 * UNIT)
    if kind == 0x26:
        (x1, y1), (x2, y2) = _xy(r), _xy(r, 12)
        return Shape("rect", layer, [(x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1)])
    return None


def _label(r: bytes, kind: str, text: str = "") -> Label:
    a = _u16(r, 16)
    return Label(kind, r[3], _xy(r), round(_u16(r, 12) * 2 * UNIT, 4), (a >> 10 & 3) * 90, bool(a & 0x1000), text)


class _Tree(_Reader):
    """The records as the model above. `k` is always the index of the container record."""

    def __init__(self, data: bytes):
        super().__init__(data)
        self.unknown: dict[int, int] = {}
        self.unresolved: list[str] = []          # variants whose pin to pad table fits neither layout

    def drawing(self, a: int, b: int, shapes: list, texts: list) -> None:
        k = a
        while k < b:
            r = self.rec(k)
            if r[0] == 0x21:                 # a polygon and its edges
                n = _u16(r, 2)
                pts = [_xy(self.rec(q)) for q in range(k + 1, k + 1 + n)]
                if pts:
                    shapes.append(Shape("polygon", r[3] or self.rec(k + 1)[3], [*pts, pts[0]]))
                k += n
            elif r[0] == 0x31:
                texts.append(_label(r, "text", self.text(r)))
            elif (s := _shape(r)) is not None:
                shapes.append(s)
            else:
                self.unknown[r[0]] = self.unknown.get(r[0], 0) + 1
            k += 1

    def library(self, k: int) -> tuple[EagleLibrary, int]:
        r = self.rec(k)
        lib = EagleLibrary(self.text(r))
        k += 1
        for size, read in zip((_u32(r, 4), _u32(r, 8), _u32(r, 12)), (self._devices, self._symbols, self._packages)):
            read(lib, k + 1, k + size)
            k += size
        for dev in lib.devices:
            for var in dev.variants:
                self._connect(lib, dev, var)
        return lib, k

    def _connect(self, lib: EagleLibrary, dev: Device, var: Variant) -> None:
        """Which pads each pin has. Every pad has an entry with its gate and pin, packed in one byte: the pin takes the
        bits its largest gate needs, at least 4, and the gate the rest. What does not fit takes two bytes, 4 bits and 12."""
        if not var.package:
            return
        names = lib.packages[var.package - 1].pads
        sizes = [len(lib.symbols[g.symbol - 1].pins) for g in dev.gates]
        if not any(sizes):
            return
        pins = {(g, p) for g, n in enumerate(sizes, 1) for p in range(1, n + 1)}
        bits = max(4, max(sizes).bit_length())
        if bits < 8 and len(sizes) < 1 << (8 - bits):
            entries = [(b >> bits, b & (1 << bits) - 1) for b in var.raw]
        else:
            entries = [(w >> 12, w & 0xFFF) for w in struct.unpack_from(f"<{len(var.raw) // 2}H", var.raw)]
        used = {k: e for k, e in enumerate(entries) if e != (0, 0)}
        if not used or not set(used.values()) <= pins or max(used) >= len(names):
            self.unresolved.append(f"{lib.name}:{dev.name}{var.name}")
            return
        for k, e in used.items():
            var.pads.setdefault(e, []).append(names[k])

    def _expect(self, k: int, *kinds: int) -> bytes:
        r = self.rec(k)
        if r[0] not in kinds:
            raise EagleError(f"Record {k} is of type 0x{r[0]:02X} where 0x{kinds[0]:02X} was expected.",
                             remedy="Export the schematic from Eagle 6 or later (it writes XML), or import its PDF.")
        return r

    def _devices(self, lib: EagleLibrary, k: int, end: int) -> None:
        while k < end:
            r = self._expect(k, 0x37)
            dev = Device(self.text(r, 2), self.text(r, 0))
            k += 1
            stop = k + _u16(r, 4)
            while k < stop:
                v = self._expect(k, 0x36)
                var = Variant(self.text(v, 1), _u16(v, 4))
                n = _u16(v, 2)
                var.raw = b"".join(self._expect(q, 0x3C)[2:] for q in range(k + 1, k + 1 + n))
                dev.variants.append(var)
                k += n + 1
            for q in range(k, k + _u16(r, 2)):
                g = self._expect(q, 0x2D)
                dev.gates.append(Gate(self.text(g), _u16(g, 14), g[12]))
            k += _u16(r, 2)
            lib.devices.append(dev)

    def _symbols(self, lib: EagleLibrary, k: int, end: int) -> None:
        while k < end:
            r = self._expect(k, 0x1D)
            sym, n = Symbol(self.text(r)), _u16(r, 2)
            rest = []
            for q in range(k + 1, k + 1 + n):
                p = self.rec(q)
                if p[0] == 0x2C:
                    d = p[12] & 15
                    sym.pins.append(SymPin(self.text(p), _xy(p), LENGTHS[p[12] >> 4 & 3], (p[12] >> 6) * 90,
                                           DIRECTIONS[d] if d < len(DIRECTIONS) else "pas", p[2] >> 6))
                else:
                    rest.append(q)
            pins = set(range(k + 1, k + 1 + n)) - set(rest)
            run = k + 1
            for q in [*sorted(pins), k + 1 + n]:
                self.drawing(run, q, sym.shapes, sym.texts)
                run = q + 1
            lib.symbols.append(sym)
            k += n + 1

    def _packages(self, lib: EagleLibrary, k: int, end: int) -> None:
        while k < end:
            r = self._expect(k, 0x1E)
            n = _u16(r, 2)
            pack = Package(self.text(r, 1))
            for q in range(k + 1, k + 1 + n):
                p = self.rec(q)
                if p[0] in (0x2A, 0x2B):
                    pack.pads.append(self.text(p))
            lib.packages.append(pack)
            k += n + 1

    def sheet(self, k: int, number: int, parts: list[PartRec]) -> tuple[Sheet, int]:
        r = self._expect(k, 0x1A)
        out = Sheet()
        drawn, n_parts, n_bus, n_net = _u16(r, 2), _u32(r, 12), _u32(r, 16), _u32(r, 20)
        k += 1
        self.drawing(k, k + drawn, out.shapes, out.texts)
        k += drawn
        here = self._parts(k, k + n_parts, number, parts)
        k += n_parts
        self._nets(k, k + n_bus, 0x3A, out.buses, here)
        k += n_bus
        self._nets(k, k + n_net, 0x1F, out.nets, here)
        return out, k + n_net

    def _parts(self, k: int, end: int, sheet: int, parts: list[PartRec]) -> list[PartRec]:
        """The parts of one sheet, in the order its nets count them. A part drawn on several sheets is in each."""
        here = []
        while k < end:
            r = self._expect(k, 0x38)
            n = _u16(r, 2)
            name = self.text(r, 0)
            part = next((p for p in parts if p.name == name), None)
            if part is None:
                part = PartRec(name, self.text(r, 1), _u16(r, 4), _u16(r, 6), r[8])
                parts.append(part)
            here.append(part)
            for q in range(k + 1, k + 1 + n):
                p = self.rec(q)
                if p[0] == 0x30:
                    a = _u16(p, 16)
                    part.instances.append(Instance(_u16(p, 14), _xy(p), (a >> 10 & 3) * 90, bool(a & 0x1000),
                                                   bool(p[18]), sheet=sheet))
                elif p[0] in (0x34, 0x35) and part.instances:
                    part.instances[-1].texts.append(_label(p, "name" if p[0] == 0x34 else "value"))
                elif p[0] != 0x3F:
                    self.unknown[p[0]] = self.unknown.get(p[0], 0) + 1
            k += n + 1
        return here

    def _nets(self, k: int, end: int, kind: int, nets: list[Net], here: list[PartRec]) -> None:
        while k < end:
            r = self._expect(k, kind)
            net, stop = Net(self.text(r)), k + 1 + _u16(r, 2)
            k += 1
            while k < stop:
                s = self._expect(k, 0x20)
                seg = Segment()
                for q in range(k + 1, k + 1 + _u16(s, 2)):
                    p = self.rec(q)
                    if p[0] == 0x22:
                        seg.wires.append((_xy(p), _xy(p, 12)))
                    elif p[0] == 0x27:
                        seg.junctions.append(_xy(p))
                    elif p[0] == 0x33:
                        seg.labels.append(_label(p, "label"))
                    elif p[0] == 0x3D:
                        if not 0 < _u16(p, 4) <= len(here):
                            raise EagleError(f"Net {net.name} names part {_u16(p, 4)} of {len(here)} on its sheet.")
                        seg.pins.append((here[_u16(p, 4) - 1], _u16(p, 6), _u16(p, 8)))
                    else:
                        self.unknown[p[0]] = self.unknown.get(p[0], 0) + 1
                net.segments.append(seg)
                k += 1 + _u16(s, 2)
            nets.append(net)


def read(path: str | Path) -> Schematic:
    try:
        return _read(Path(path))
    except (IndexError, struct.error) as exc:
        raise EagleError(f"{Path(path).name} is damaged: a record points outside the file ({exc}).") from exc


def _read(path: Path) -> Schematic:
    if not is_binary(path):
        raise EagleError(f"{path.name} is not an Eagle binary file.")
    t = _Tree(path.read_bytes())
    k = next((q for q in range(t.n) if t.rec(q)[0] == 0x14), None)
    if k is None:
        raise EagleError(f"{path.name} holds no schematic (an Eagle board or library?).", remedy="Pass the .sch file.")
    head = t.rec(k)
    first_sheet = k + _u32(head, 4)
    libraries, parts, sheets = [], [], []
    k += 1
    while k < first_sheet:
        t._expect(k, 0x15)
        lib, k = t.library(k)
        libraries.append(lib)
    for number in range(1, _u32(head, 12) + 1):
        sheet, k = t.sheet(k, number, parts)
        sheets.append(sheet)
    start = t.rec(0)
    out = Schematic(f"{start[8]}.{start[9]:02d}", libraries, parts, sheets)
    if t.unknown:
        out.warnings.append({"kind": "records_not_understood",
                             "types": {f"0x{a:02X}": n for a, n in sorted(t.unknown.items())}})
    if t.unresolved:
        out.warnings.append({"kind": "pads_not_resolved", "devices": sorted(set(t.unresolved))})
    if k != t.n:
        out.warnings.append({"kind": "records_after_the_last_sheet", "count": t.n - k})
    return out
