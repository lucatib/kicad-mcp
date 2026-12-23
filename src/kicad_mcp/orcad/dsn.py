"""Reader for OrCAD Capture .DSN designs (the OLE compound file Capture saves).

The streams of interest:

  Library                      fonts, page defaults and the string table that
                               property names/values index into
  Cache                        every symbol the design uses: library parts
                               (graphics, pins), packages (pin numbers per
                               unit, footprint), power/global, port and
                               off-page symbols, title blocks
  Views/<sch>/Pages/<page>     one per sheet page: wires with their net ids and
                               aliases, placed parts with absolute pin points,
                               ports, globals (power), off-page connectors,
                               no-connect markers, bus entries, graphics, text
  Views/<sch>/Hierarchy/...    net names per net id

Every record ("structure") starts with prefixes -- n-1 long ones (type u8,
size u32, 4 zero bytes; the first's size gives the record's end: prefix
offset + 9 + size) and one short one (type u8, i16 count, count property
pairs of string-table indices) -- then the preamble (magic FF E4 5C 39, u32
length, that many bytes). Integers are little-endian; strings are u16 length,
text, NUL. Coordinates are in 1/100 inch with y pointing down.

The layouts follow the reverse engineering of OpenOrCadParser (MIT,
Dominik Wernberger) and were checked against real Capture 9/10 designs.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import ToolInputError

MAGIC = b"\xff\xe4\x5c\x39"

# Structure types
PAGE = 10
DRAWN_INSTANCE = 12
PLACED_INSTANCE = 13
T0X10 = 16
WIRE_SCALAR, WIRE_BUS = 20, 21
PORT = 23
LIBRARY_PART = 24
PIN_SCALAR, PIN_BUS = 26, 27
BUS_ENTRY = 29
PACKAGE = 31
DEVICE = 32
GLOBAL_SYMBOL, PORT_SYMBOL, OFFPAGE_SYMBOL = 33, 34, 35
GLOBAL, OFFPAGE = 37, 38
DISPLAY_PROP = 39
ALIAS = 49
TITLE_BLOCK_SYMBOL, TITLE_BLOCK = 64, 65
ERC_SYMBOL, ERC_OBJECT = 75, 77
PART_CELL = 6

# Primitive types (each written twice at the start of the primitive)
P_RECT, P_LINE, P_ARC, P_ELLIPSE, P_POLYGON, P_POLYLINE, P_TEXT, P_BITMAP, P_VECTOR, P_BEZIER = (
    40, 41, 42, 43, 44, 45, 46, 47, 48, 87)

PORT_TYPES = {0: "input", 1: "bidirectional", 2: "output", 3: "open_collector", 4: "passive",
              5: "tri_state", 6: "open_emitter", 7: "power_in"}


class DsnError(ValueError):
    pass


class Reader:
    def __init__(self, data: bytes, pos: int = 0):
        self.b = data
        self.p = pos

    def u8(self) -> int:
        v = self.b[self.p]
        self.p += 1
        return v

    def u16(self) -> int:
        v = struct.unpack_from("<H", self.b, self.p)[0]
        self.p += 2
        return v

    def i16(self) -> int:
        v = struct.unpack_from("<h", self.b, self.p)[0]
        self.p += 2
        return v

    def u32(self) -> int:
        v = struct.unpack_from("<I", self.b, self.p)[0]
        self.p += 4
        return v

    def i32(self) -> int:
        v = struct.unpack_from("<i", self.b, self.p)[0]
        self.p += 4
        return v

    def text(self) -> str:
        n = self.u16()
        end = self.p + n
        if end >= len(self.b) or self.b[end] != 0:
            raise DsnError(f"bad string at {self.p - 2}")
        t = self.b[self.p:end].decode("cp1252", "replace")
        self.p = end + 1
        return t

    def is_text(self, pos: int | None = None) -> bool:
        p = self.p if pos is None else pos
        if p + 2 > len(self.b):
            return False
        n = struct.unpack_from("<H", self.b, p)[0]
        return (0 < n < 400 and p + 2 + n < len(self.b) and self.b[p + 2 + n] == 0
                and all(x >= 32 for x in self.b[p + 2:p + 2 + n]))

    def record(self) -> tuple[int, int, list[tuple[int, int]]]:
        """Read prefixes and preamble; returns (type, end offset, property pairs)."""
        b, st = self.b, self.p
        t = b[st]
        for k in range(10, 0, -1):
            q, stops, ok = st, [], True
            for _ in range(k - 1):
                if q + 9 > len(b) or b[q] != t or b[q + 5:q + 9] != b"\0\0\0\0":
                    ok = False
                    break
                stops.append(q + 9 + struct.unpack_from("<I", b, q + 1)[0])
                q += 9
            if not ok or q + 3 > len(b) or b[q] != t:
                continue
            n = struct.unpack_from("<h", b, q + 1)[0]
            q += 3
            pairs = []
            if n > 0:
                pairs = [struct.unpack_from("<II", b, q + 8 * i) for i in range(n)]
                q += 8 * n
            if b[q:q + 4] == MAGIC:
                self.p = q + 4
                n = self.u32()
                self.p += n
                return t, (max(stops) if stops else len(b)), pairs
        raise DsnError(f"no record header at {st} (type {t})")


# --- data model ---------------------------------------------------------------------


@dataclass
class Primitive:
    kind: str            # line, rect, arc, ellipse, polygon, polyline, bezier, text
    points: list[tuple[int, int]] = field(default_factory=list)
    arc: tuple | None = None          # (x1, y1, x2, y2, sx, sy, ex, ey): bbox, start, end
    fill: bool = False
    text: str = ""
    font: int = 0


@dataclass
class Pin:
    name: str
    start: tuple[int, int]
    hot: tuple[int, int]
    shape: int
    etype: str
    index: int = 0


@dataclass
class LibPart:
    name: str                 # "R.Normal"
    library: str
    primitives: list[Primitive]
    pins: list[Pin]
    bbox: tuple[int, int, int, int]
    show_pin_names: bool = True
    show_pin_numbers: bool = True
    ref_prefix: str = ""


@dataclass
class Device:
    unit: str
    pins: list[str | None]    # pin numbers, by symbol pin index


@dataclass
class Package:
    name: str
    library: str
    ref_prefix: str
    footprint: str
    devices: list[Device]


@dataclass
class Graphic:          # globals, ports, off-page connectors, title blocks, texts, graphics
    kind: int
    symbol: str
    name: str           # net name for globals/ports/off-page; text for comment text
    x: int
    y: int
    w: int
    h: int
    rotation: int = 0
    mirror: bool = False
    primitives: list[Primitive] = field(default_factory=list)
    props: dict = field(default_factory=dict)


@dataclass
class DisplayProp:
    name: str
    x: int
    y: int
    rotation: int
    visible: int


@dataclass
class Instance:
    reference: str
    value: str
    symbol: str          # LibPart name, "R.Normal"
    library: str
    package: str
    x: int
    y: int
    orientation: int
    props: dict
    display: list[DisplayProp]
    pins: list[tuple[int, int, int, int]]   # (pin index 1-based, x, y, wire id)
    dbid: int = 0
    unit: int = 1
    span: tuple[int, int] = (0, 0)


@dataclass
class Block:
    """A hierarchical block: a box on a page standing for another schematic of the design."""
    reference: str
    schematic: str
    x: int
    y: int
    orientation: int
    props: dict
    part: LibPart                           # its box and pins; pin names are the child's port names
    pins: list[tuple[int, int, int, int]]   # as Instance.pins
    child: "Page | None" = None             # the page it stands for, once found


@dataclass
class Wire:
    id: int
    net: int
    x1: int
    y1: int
    x2: int
    y2: int
    bus: bool
    aliases: list[tuple[str, int, int, int]]   # (name, x, y, rotation)


@dataclass
class Page:
    name: str
    width: int           # mils
    height: int
    nets: dict[int, list[str]]   # net id -> its names (aliases and globals give one net several)
    wires: list[Wire]
    instances: list[Instance]
    ports: list[Graphic]
    globals: list[Graphic]
    offpage: list[Graphic]
    no_connects: list[tuple[int, int]]
    bus_entries: list[tuple[int, int, int, int]]
    graphics: list[Graphic]
    title_blocks: list[Graphic]
    blocks: list[Block] = field(default_factory=list)
    scope: str = ""      # "" on the design's own pages; the schematic's name on a block's page


@dataclass
class Design:
    path: Path
    schematic: str
    strings: list[str]
    pages: list[Page]
    parts: dict[tuple[str, str], LibPart]
    packages: dict[tuple[str, str], Package]
    symbols: dict[str, Graphic]       # power/port/off-page symbol graphics by name
    page_order: list[str]
    warnings: list[str] = field(default_factory=list)
    schematics: dict[str, list[str]] = field(default_factory=dict)   # every schematic of the file: its pages
    unread_pages: list[str] = field(default_factory=list)            # pages of this schematic lost to an error

    by_index: dict[tuple[str, str, str], bool] = field(default_factory=dict)

    def pin_number(self, symbol: str, library: str, package: str, unit: int, index: int) -> str:
        """The pad a symbol pin goes to: the package's number for it, or else what stands in for one.

        Parts drawn without numbers keep them as pin names (1, 2, 4, 6 of an
        optocoupler) or, when the names are words (ANODE, GATE), in the order
        of their pins. `by_index` holds what a board's own pads say about it.
        """
        pkg = self.package(package, library) if package else None
        if pkg and pkg.devices:
            pins = pkg.devices[min(max(unit, 1), len(pkg.devices)) - 1].pins
            if 0 < index <= len(pins) and pins[index - 1]:
                return pins[index - 1]
            if len(pkg.devices) > 1:
                return str(index)
        part = self.part(symbol, library)
        pin = next((p for p in part.pins if p.index == index), None) if part else None
        if pin is None or not pin.name:
            return str(index)
        key = (symbol, library, package)
        if key not in self.by_index:
            names = [p.name for p in part.pins]
            self.by_index[key] = (len(set(names)) < len(names)
                                  or not all(re.fullmatch(r"[A-Za-z]{0,2}\d+", n) for n in names))
        return str(index) if self.by_index[key] else pin.name

    def part(self, name: str, library: str) -> LibPart | None:
        return self.parts.get((name, library)) or next(
            (p for (n, _), p in self.parts.items() if n == name), None)

    def package(self, name: str, library: str) -> Package | None:
        return self.packages.get((name, library)) or next(
            (p for (n, _), p in self.packages.items() if n == name), None)


# --- streams ------------------------------------------------------------------------


def _strings(data: bytes) -> tuple[list[str], str]:
    r = Reader(data)
    intro = data[:32].split(b"\0")[0].decode("ascii", "replace")
    if not intro.startswith("OrCAD Windows"):
        raise DsnError("not an OrCAD Capture design (Library stream)")
    r.p = 32
    major, _minor = r.u16(), r.u16()
    r.p += 12
    fonts = r.u16()
    r.p += 60 * max(0, fonts - 1)
    # 24 settings after their count; Capture 7 (major 1) stores 17 of them and no count
    n = r.u16() if major > 1 else 17
    r.p += 2 * n + 8
    for _ in range(8):
        r.text()
    r.p += 156
    count = r.u16() if major < 3 else r.u32()
    strings = [r.text() for _ in range(count)]
    schematic = ""
    try:
        for _ in range(r.u16()):
            r.text()
            r.text()
        r.p += 8
        schematic = r.text()
    except (DsnError, struct.error, IndexError):
        pass
    return strings, schematic


def _prim(r: Reader) -> Primitive | None:
    t = r.u8()
    if r.u8() != t:
        raise DsnError(f"primitive type mismatch at {r.p - 2}")
    n = r.u32()
    r.p += 4
    start = r.p
    end = start + n
    if n >= 8 and r.b[end - 8:end - 4] == MAGIC:    # some files count the preamble and length that follow
        n, end = n - 8, end - 8
    if t == P_LINE:
        x1, y1, x2, y2 = (r.i32() for _ in range(4))
        p = Primitive("line", [(x1, y1), (x2, y2)])
    elif t == P_RECT:
        x1, y1, x2, y2 = (r.i32() for _ in range(4))
        fill = False
        if n >= 32:
            r.p += 8
            fill = r.u32() == 0
        p = Primitive("rect", [(x1, y1), (x2, y2)], fill=fill)
    elif t == P_ELLIPSE:
        x1, y1, x2, y2 = (r.i32() for _ in range(4))
        fill = False
        if n >= 32:
            r.p += 8
            fill = r.u32() == 0
        p = Primitive("ellipse", [(x1, y1), (x2, y2)], fill=fill)
    elif t == P_ARC:
        v = tuple(r.i32() for _ in range(8))
        p = Primitive("arc", arc=v)
    elif t in (P_POLYGON, P_POLYLINE, P_BEZIER):
        fill = False
        head = n - 2
        # line style/width (8) and, for polygons, fill/hatch (8) precede the count
        for skip in ((0, 8, 16) if t == P_POLYGON else (0, 8)):
            cnt = struct.unpack_from("<H", r.b, start + skip)[0]
            if skip + 2 + 4 * cnt == n:
                break
        else:
            skip = (n - 2) % 4
            cnt = (n - 2 - skip) // 4
        if t == P_POLYGON and skip == 16:
            fill = struct.unpack_from("<I", r.b, start + 8)[0] == 0
        del head
        r.p = start + skip + 2
        pts = []
        for _ in range(cnt):
            y, x = r.i16(), r.i16()
            pts.append((x, y))
        kind = {P_POLYGON: "polygon", P_POLYLINE: "polyline", P_BEZIER: "bezier"}[t]
        p = Primitive(kind, pts, fill=fill)
    elif t == P_TEXT:
        x, y, x2, y2, x1, y1 = (r.i32() for _ in range(6))
        font = r.u16()
        r.p += 2
        txt = r.text()
        p = Primitive("text", [(x, y), (x1, y1), (x2, y2)], text=txt, font=font)
    else:
        p = None
    r.p = end
    if r.b[r.p:r.p + 4] == MAGIC:
        r.p += 4
        n = r.u32()
        r.p += n
    return p


def _prims(r: Reader, count: int, stop: int) -> list[Primitive]:
    out = []
    for _ in range(count):
        if r.p + 2 > stop:
            break
        t = r.b[r.p]
        if t == P_VECTOR:
            # a symbol vector: prefixes, preamble, x, y, count, small-prefixed primitives, name
            _, end, _ = r.record()
            r.p = end
            continue
        if r.b[r.p + 1] != t:
            # unknown padding: find the next double-type primitive
            for q in range(r.p, min(stop, r.p + 64)):
                if r.b[q] in (P_RECT, P_LINE, P_ARC, P_ELLIPSE, P_POLYGON, P_POLYLINE, P_TEXT, P_BEZIER) \
                        and r.b[q + 1] == r.b[q]:
                    r.p = q
                    break
            else:
                break
        p = _prim(r)
        if p is not None:
            out.append(p)
    return out


def _display(r: Reader, strings: list[str]) -> DisplayProp:
    _, end, _ = r.record()
    idx = r.u32()
    x, y = r.i16(), r.i16()
    bits = r.u16()
    r.u8()
    vis = r.u16()
    r.p = end
    return DisplayProp(strings[idx] if idx < len(strings) else "", x, y, bits >> 14, vis)


def _pin(r: Reader, strings: list[str]) -> Pin:
    _, end, _ = r.record()
    name = r.text()
    sx, sy, hx, hy = (r.i32() for _ in range(4))
    shape = r.u16()
    r.p += 2
    etype = PORT_TYPES.get(r.u32(), "passive")
    r.p = end
    return Pin(name, (sx, sy), (hx, hy), shape, etype)


def _library_part(r: Reader, strings: list[str]) -> LibPart:
    _, end, _ = r.record()
    name = r.text()
    library = r.text()
    r.p += 4
    prims = _prims(r, r.u16(), end)
    # symbol bounding box, then the pins
    x1, y1, x2, y2 = r.i16(), r.i16(), r.i16(), r.i16()
    pins = []
    for i in range(r.u16()):
        if r.b[r.p] == 0:
            r.p += 1
            continue
        pin = _pin(r, strings)
        pin.index = i + 1
        pins.append(pin)
    for _ in range(r.u16()):
        _display(r, strings)
    show_names = show_numbers = True
    prefix = ""
    flags = r.b[end - 2] if end - 2 > r.p else 0
    show_names = bool(flags & 1)
    show_numbers = not (flags & 4)
    # the reference prefix: the last-but-one string before the flags
    try:
        q = r.p
        while q < end - 4:
            if r.is_text(q):
                n = struct.unpack_from("<H", r.b, q)[0]
                prefix = r.b[q + 2:q + 2 + n].decode("cp1252", "replace")
                break
            q += 1
    except Exception:  # noqa: BLE001
        prefix = ""
    r.p = end
    return LibPart(name, library, prims, pins, (x1, y1, x2, y2), show_names, show_numbers, prefix)


def _package(r: Reader) -> Package:
    _, end, _ = r.record()
    name = r.text()
    library = r.text()
    ref = r.text()
    r.text()
    footprint = r.text()
    devices = []
    for _ in range(r.u16()):
        _, dend, _ = r.record()
        unit = r.text()
        r.text()
        pins: list[str | None] = []
        for _ in range(r.u16()):
            if struct.unpack_from("<h", r.b, r.p)[0] == -1:
                r.p += 2
                pins.append(None)
                continue
            pins.append(r.text())
            r.u8()
        devices.append(Device(unit, pins))
        r.p = dend
    r.p = end
    return Package(name, library, ref, footprint, devices)


def _symbol_graphic(r: Reader, t: int, name: str, strings: list[str]) -> Graphic:
    """Global, port, off-page and title-block symbols: name, library, color, primitives, pins."""
    _, end, _ = r.record()
    if t == PORT_SYMBOL:
        r.text()
        r.text()
        r.p += 4
    else:
        r.text()
        r.text()
        r.p += 4
    prims = _prims(r, r.u16(), end)
    pins = []
    try:
        r.p += 8
        for _ in range(r.u16()):
            if r.b[r.p] == 0:
                r.p += 1
                continue
            pins.append(_pin(r, strings))
    except Exception:  # noqa: BLE001
        pins = []
    g = Graphic(t, name, name, 0, 0, 0, 0, primitives=prims)
    g.props["pins"] = pins
    r.p = end
    return g


def _cache(data: bytes, strings: list[str], warnings: list[str]):
    parts: dict[tuple[str, str], LibPart] = {}
    packages: dict[tuple[str, str], Package] = {}
    symbols: dict[str, Graphic] = {}
    r = Reader(data, 4)
    if len(data) <= 10:
        return parts, packages, symbols
    while r.p < len(data) - 4:
        if not (r.is_text() and r.is_text(r.p + 2 + struct.unpack_from("<H", data, r.p)[0] + 3)):
            for d in range(1, 96):
                q = r.p + d
                if r.is_text(q):
                    q2 = q + 3 + struct.unpack_from("<H", data, q)[0]
                    if q2 + 2 < len(data) and 0 < struct.unpack_from("<H", data, q2)[0] < 8 and r.is_text(q2 + 2):
                        r.p = q
                        break
            else:
                break
        name = r.text()
        for _ in range(r.u16()):
            library = r.text()
            r.p += 8
            t = r.u16()
            start = r.p
            try:
                if t == LIBRARY_PART:
                    part = _library_part(r, strings)
                    parts[(part.name, part.library)] = part
                elif t == PACKAGE:
                    pkg = _package(r)
                    packages[(pkg.name, pkg.library)] = pkg
                elif t in (GLOBAL_SYMBOL, PORT_SYMBOL, OFFPAGE_SYMBOL):
                    symbols.setdefault(name, _symbol_graphic(r, t, name, strings))
                else:
                    r.p = start
                    _, end, _ = r.record()
                    r.p = end
            except (DsnError, struct.error, IndexError) as exc:
                warnings.append(f"cache entry {name!r} (type {t}) unreadable: {exc}")
                r.p = start
                _, end, _ = r.record()
                r.p = end
    return parts, packages, symbols


def _graphic_inst(r: Reader, strings: list[str], kind: int) -> Graphic:
    _, end, pairs = r.record()
    name_idx = r.u32()
    r.u32()
    symbol = r.text()
    r.u32()
    _ly, _lx, h, w, x, y = (r.i16() for _ in range(6))
    r.u8()
    orient = r.u8()
    r.p += 2
    display = [_display(r, strings) for _ in range(r.u16())]
    flag = r.u8()
    prims: list[Primitive] = []
    if flag == 0x02:
        try:
            _, send, _ = r.record()
            r.text()
            r.text()
            r.p += 4
            prims = _prims(r, r.u16(), send)
        except (DsnError, struct.error, IndexError):
            prims = []
    name = strings[name_idx] if 0 < name_idx < len(strings) else ""
    g = Graphic(kind, symbol, name, x, y, w, h, rotation=orient & 3, mirror=bool(orient & 4),
                primitives=prims, props={strings[a]: strings[v] for a, v in pairs
                                         if a < len(strings) and v < len(strings)})
    g.props["display"] = display
    r.p = end
    return g


def _page(data: bytes, strings: list[str], warnings: list[str]) -> Page:
    r = Reader(data)
    _, _, _ = r.record()
    name = r.text()
    r.text()
    settings = r.p
    r.p += 156
    width, height = struct.unpack_from("<II", data, settings + 24)
    titles = [_graphic_inst(r, strings, TITLE_BLOCK) for _ in range(r.u16())]
    for _ in range(r.u16()):
        r.p += 13
        r.text()
        r.p += 16
    for _ in range(r.u16()):
        r.p += 13
        r.text()
        r.p += 16
        m = r.u16()
        r.p += 4 * m
    nets: dict[int, list[str]] = {}
    for _ in range(r.u16()):
        n = r.text()
        nets.setdefault(r.u32(), []).append(n)
    wires = []
    for _ in range(r.u16()):
        t, end, _ = r.record()
        wid = r.u32()
        net = r.u32()
        r.u32()
        x1, y1, x2, y2 = (r.i32() for _ in range(4))
        r.u8()
        aliases = []
        for _ in range(r.u16()):
            _, aend, _ = r.record()
            ax, ay = r.i32(), r.i32()
            r.u32()
            rot = r.u32()
            r.u32()
            aliases.append((r.text(), ax, ay, rot & 3))
            r.p = aend
        wires.append(Wire(wid, net, x1, y1, x2, y2, t == WIRE_BUS, aliases))
        r.p = end
    instances = []
    for _ in range(r.u16()):
        start = r.p
        _, end, pairs = r.record()
        r.u32()
        lib_idx = r.u32()
        symbol = r.text()
        dbid = r.u32()
        r.p += 8
        x, y = r.i16(), r.i16()
        r.u8()
        orient = r.u8()
        r.p += 2
        display = [_display(r, strings) for _ in range(r.u16())]
        r.u8()
        ref = r.text()
        value_idx = r.u32()
        r.p += 10
        pins = []
        for _ in range(r.u16()):
            _, pend, _ = r.record()
            idx = abs(r.i16())          # negative on a pin marked "no connect"
            px, py = r.i16(), r.i16()
            wire = r.u32()
            pins.append((idx, px, py, wire))
            r.p = pend
        package, unit = "", 1
        try:
            package = r.text()
            if r.p + 2 <= end:
                unit = r.u16() + 1
        except DsnError:
            pass
        props = {strings[a]: strings[v] for a, v in pairs if a < len(strings) and v < len(strings)}
        instances.append(Instance(ref, strings[value_idx] if value_idx < len(strings) else "",
                                  symbol, strings[lib_idx] if lib_idx < len(strings) else "",
                                  package, x, y, orient, props, display, pins, dbid, unit, (start, end)))
        r.p = end
    ports = [_graphic_inst(r, strings, PORT) for _ in range(r.u16())]
    globs = []
    for _ in range(r.u16()):
        globs.append(_graphic_inst(r, strings, GLOBAL))
        r.p += 5
    offs = []
    for _ in range(r.u16()):
        offs.append(_graphic_inst(r, strings, OFFPAGE))
        r.p += 5
    ncs = []
    for _ in range(r.u16()):
        g = _graphic_inst(r, strings, ERC_OBJECT)
        ncs.append((g.x, g.y))
    entries = []
    for _ in range(r.u16()):
        _, end, _ = r.record()
        r.u32()
        entries.append(tuple(r.i32() for _ in range(4)))
        r.p = end
    graphics = []
    for _ in range(r.u16()):
        graphics.append(_graphic_inst(r, strings, data[r.p]))
    return Page(name, width, height, nets, wires, instances, ports, globs, offs, ncs, entries, graphics, titles)


def _stream_name(name: str) -> str:
    """A schematic or page name as the user wrote it: a compound file cannot store "/", so Capture writes \\x02."""
    return name.replace("\x02", "/")


def _attach_blocks(pages: list[Page], by_view: dict, pages_of, unread: list[str], warnings: list[str]) -> None:
    """Read the schematic each hierarchical block stands for and add its page to `pages`.

    A block whose schematic cannot follow as one KiCad sheet stays a box, and
    is named in `unread`: missing from the file, of several pages, used twice
    (its second set of references is not in the pages), or repeating parts the
    design's own pages already hold.
    """
    todo = [b for p in pages for b in p.blocks]
    refs = {i.reference for p in pages for i in p.instances}
    used: set[str] = set()
    while todo:
        block = todo.pop(0)
        view = next((v for v in by_view if v.lower() == block.schematic.lower()), None)
        why = ""
        if view is None:
            why = "the design holds no schematic of that name"
        elif view in used:
            why = "it is used by more than one block"
        elif len(by_view[view]) != 1:
            why = f"it has {len(by_view[view])} pages"
        else:
            used.add(view)
            child = pages_of(view)
            if not child:
                continue           # pages_of has said why
            mine = {i.reference for i in child[0].instances}
            if mine and len(mine & refs) > len(mine) / 2:
                warnings.append(f"block {block.reference!r} not followed into {view!r}: "
                                "its parts are on the design's own pages already")
                continue
            block.child = child[0]
            child[0].scope = view
            pages.append(child[0])
            refs |= mine
            todo += child[0].blocks
            continue
        unread.append(f"block {block.reference}")
        warnings.append(f"block {block.reference!r} not followed into {block.schematic!r}: {why}")


def read(path: str | Path, schematic: str | None = None) -> Design:
    """The design's root schematic, or the one named.

    A .DSN can hold several schematics: one per board of a product, old
    revisions kept beside the current one, and the children hierarchical blocks
    stand for. `Design.schematics` lists them all.
    """
    try:
        import olefile
    except ImportError as exc:  # pragma: no cover
        raise ToolInputError("Reading OrCAD .DSN files needs the olefile package.",
                             remedy="Install dev-python/olefile.") from exc
    path = Path(path)
    if not path.is_file():
        raise ToolInputError(f"No such file: {path}")
    if not olefile.isOleFile(str(path)):
        raise ToolInputError(f"{path.name} is not an OrCAD Capture design (.DSN, an OLE file).")
    from . import dsn_legacy
    ole = olefile.OleFileIO(str(path))
    try:
        streams = ["/".join(e) for e in ole.listdir()]
        if "Library" not in streams:
            raise ToolInputError(f"{path.name}: no Library stream; not a Capture design.")
        library = ole.openstream("Library").read()
        strings, root = _strings(library)
        major = struct.unpack_from("<H", library, 32)[0]
        warnings: list[str] = []
        by_view: dict[str, list[str]] = {}
        for s in streams:
            if s.startswith("Views/") and "/Pages/" in s:
                by_view.setdefault(_stream_name(s.split("/")[1]), []).append(s)
        schematics = {v: [_stream_name(s.split("/")[-1]) for s in ss] for v, ss in by_view.items()}
        if schematic is not None:
            chosen = next((v for v in by_view if v.lower() == schematic.lower()), None)
            if chosen is None:
                raise ToolInputError(f"{path.name} has no schematic named {schematic!r}.",
                                     remedy="It holds: " + ", ".join(sorted(by_view)) + ".")
        else:
            chosen = root if root in by_view else next(iter(by_view), "")
            if len(by_view) > 1 and chosen != root:
                warnings.append(f"the design's root schematic {root!r} has no pages; read {chosen!r} instead")
        cache = ole.openstream("Cache").read() if "Cache" in streams else b""
        page_data = {s: ole.openstream(s).read() for ss in by_view.values() for s in ss}
        if dsn_legacy.is_legacy(cache):
            parts, packages, symbols = dsn_legacy.cache(cache, strings, warnings, major)
        else:
            parts, packages, symbols = _cache(cache, strings, warnings)
        unread: list[str] = []

        def pages_of(view: str) -> list[Page]:
            pages, old = [], []
            for s in by_view[view]:
                legacy = dsn_legacy.is_legacy(page_data[s])
                try:
                    page = (dsn_legacy.page(page_data[s], strings, warnings, major) if legacy
                            else _page(page_data[s], strings, warnings))
                except (DsnError, struct.error, IndexError) as exc:
                    name = _stream_name(s.split("/")[-1])
                    unread.append(name if view == chosen else f"{view}/{name}")
                    warnings.append(f"page {name!r} unreadable: {exc}")
                    continue
                pages.append(page)
                order.append(s)
                if legacy:
                    old.append(page)
            dsn_legacy.size_from_symbols(old, symbols)
            return pages

        order: list[str] = []
        pages = pages_of(chosen) if chosen else []
        _attach_blocks(pages, by_view, pages_of, unread, warnings)
    finally:
        ole.close()
    return Design(path, chosen, strings, pages, parts, packages, symbols, order, warnings,
                  schematics, unread)
