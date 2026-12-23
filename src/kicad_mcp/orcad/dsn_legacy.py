"""Reader for the older OrCAD Capture .DSN layout (Capture 7 to 10.x era, Library major < 3).

Its records carry no lengths: no long prefixes and no FF E4 5C 39 preamble.
A record starts with a short prefix only -- type u8, i16 count, count
property pairs of u16 string-table indices (count -1 means none) -- and every
field after it must be read at its exact size to reach the next one.
Primitives have no length either: each kind has its own fixed size (lines 25
bytes, arcs 41, rectangles and ellipses 33), polygons and polylines a point
count. Otherwise the fields are those of the newer layout read by dsn.py, so
this module returns the same data model and the importer cannot tell them apart.
Capture 7 (Library major 1) differs in one place: its displayed properties are
two bytes shorter.
"""

from __future__ import annotations

import struct

from .dsn import (
    DEVICE, DRAWN_INSTANCE, GLOBAL, GLOBAL_SYMBOL, LIBRARY_PART, OFFPAGE, OFFPAGE_SYMBOL, P_ARC, P_BEZIER, P_BITMAP, P_ELLIPSE,
    P_LINE, P_POLYGON, P_POLYLINE, P_RECT, P_TEXT, P_VECTOR, PACKAGE, PLACED_INSTANCE, PORT, PORT_SYMBOL, PORT_TYPES, TITLE_BLOCK,
    WIRE_BUS, WIRE_SCALAR, Block, Device, DisplayProp, DsnError, Graphic, Instance, LibPart, Package, Page, Pin,
    Primitive, Reader, Wire,
)

PIN_INSTANCE, BUS_PIN_INSTANCE = 16, 17
DISPLAY_PROP = 39
BUS_ENTRY = 29

ERC_SYMBOL = 75
ERC_MARK = -2

# bytes after the displayed properties of a placed graphic, by what it is
_TAIL = {TITLE_BLOCK: 13, PORT: 10, GLOBAL: 6, OFFPAGE: 6}


def is_legacy(blob: bytes) -> bool:
    """True for a cache or a page written in the layout without preambles.

    Asked of each stream: a newer Capture keeps the pages of a schematic nobody
    opened as the older one wrote them.
    """
    from .dsn import MAGIC
    return len(blob) > 16 and MAGIC not in blob


class LReader(Reader):
    def __init__(self, data: bytes, pos: int = 0, major: int = 2):
        super().__init__(data, pos)
        self.major = major

    def record(self) -> tuple[int, list[tuple[int, int]]]:
        t = self.u8()
        n = self.i16()
        pairs = []
        if n > 0:
            pairs = [struct.unpack_from("<HH", self.b, self.p + 4 * i) for i in range(n)]
            self.p += 4 * n
        return t, pairs

    def expect(self, *types: int) -> list[tuple[int, int]]:
        at = self.p
        t, pairs = self.record()
        if t not in types:
            raise DsnError(f"record type {t} at {at}, expected {'/'.join(map(str, types))}")
        return pairs


def _props(pairs, strings: list[str]) -> dict:
    return {strings[a]: strings[v] for a, v in pairs if a < len(strings) and v < len(strings)}


def _prim(r: LReader, in_vector: bool = False) -> Primitive:
    at = r.p
    t = r.u8()
    if in_vector:
        r.p += 1
    if t == P_LINE:
        x1, y1, x2, y2 = (r.i32() for _ in range(4))
        r.p += 8
        return Primitive("line", [(x1, y1), (x2, y2)])
    if t in (P_RECT, P_ELLIPSE):
        x1, y1, x2, y2 = (r.i32() for _ in range(4))
        r.p += 8
        fill = r.u32() == 0
        r.p += 4
        return Primitive("rect" if t == P_RECT else "ellipse", [(x1, y1), (x2, y2)], fill=fill)
    if t == P_ARC:
        v = tuple(r.i32() for _ in range(8))
        r.p += 8
        return Primitive("arc", arc=v)
    if t in (P_POLYGON, P_POLYLINE, P_BEZIER):
        fill = False
        if t == P_POLYGON:
            fill = struct.unpack_from("<I", r.b, r.p + 8)[0] == 0
            r.p += 16
        else:
            r.p += 8
        pts = []
        for _ in range(r.u16()):
            y, x = r.i16(), r.i16()
            pts.append((x, y))
        return Primitive({P_POLYGON: "polygon", P_POLYLINE: "polyline", P_BEZIER: "bezier"}[t], pts, fill=fill)
    if t == P_TEXT:
        x, y, x2, y2, x1, y1 = (r.i32() for _ in range(6))
        font = r.u16()
        r.p += 2
        return Primitive("text", [(x, y), (x1, y1), (x2, y2)], text=r.text(), font=font)
    if t == P_BITMAP:              # a picture (a logo): its place is kept as a frame, its pixels are not
        x1, y1, x2, y2 = (r.i32() for _ in range(4))
        r.p += 16
        size = r.u32()
        if size < 40 or r.p + size > len(r.b) or struct.unpack_from("<I", r.b, r.p)[0] != 40:     # BITMAPINFOHEADER
            raise DsnError(f"bitmap not understood at {at}")
        r.p += size
        return Primitive("rect", [(x1, y1), (x2, y2)])
    raise DsnError(f"unknown primitive type {t} at {at}")


def _prims(r: LReader, in_vector: bool = False) -> list[Primitive]:
    """A counted list of primitives; a symbol vector gives its own, moved to where it is placed.

    Those inside a vector have one more byte after their type.
    """
    out: list[Primitive] = []
    for _ in range(r.u16()):
        if r.b[r.p] != P_VECTOR:
            out.append(_prim(r, in_vector))
            continue
        r.p += 1                   # the primitive's type byte; the vector's own record follows
        r.expect(P_VECTOR)
        dx, dy = r.i16(), r.i16()
        for p in _prims(r, True):
            p.points = [(x + dx, y + dy) for x, y in p.points]
            if p.arc:
                p.arc = tuple(v + (dy if i % 2 else dx) for i, v in enumerate(p.arc))
            out.append(p)
        r.text()                   # the vector's name: "Hysteresis"
    return out


def _display(r: LReader, strings: list[str]) -> DisplayProp:
    r.expect(DISPLAY_PROP)
    idx = r.u16()
    x, y = r.i16(), r.i16()
    bits = r.u16()
    r.p += 4 if r.major > 1 else 2
    return DisplayProp(strings[idx] if idx < len(strings) else "", x, y, bits >> 14, 1)


def _pin(r: LReader) -> Pin:
    r.record()
    name = r.text()
    sx, sy, hx, hy = (r.i32() for _ in range(4))
    shape = r.u16()
    r.p += 2
    etype = PORT_TYPES.get(r.u32(), "passive")
    r.p += 4
    for _ in range(r.u16()):
        _display(r, [])
    return Pin(name, (sx, sy), (hx, hy), shape, etype)


def _pins(r: LReader) -> list[Pin]:
    pins = []
    for i in range(r.u16()):
        if r.b[r.p] == 0:          # an empty pin slot
            r.p += 1
            continue
        pin = _pin(r)
        pin.index = i + 1
        pins.append(pin)
    return pins


def _library_part(r: LReader, strings: list[str]) -> LibPart:
    r.expect(LIBRARY_PART)
    name = r.text()
    library = r.text()
    r.p += 4
    prims = _prims(r)
    x1, y1, x2, y2 = r.i16(), r.i16(), r.i16(), r.i16()
    pins = _pins(r)
    for _ in range(r.u16()):
        _display(r, strings)
    r.text()
    r.text()
    prefix = r.text()
    r.text()                       # the PCB footprint the library suggests, often empty
    flags = r.u16()
    return LibPart(name, library, prims, pins, (x1, y1, x2, y2), bool(flags & 1), not flags & 4, prefix)


def _package(r: LReader) -> Package:
    r.expect(PACKAGE)
    name = r.text()
    library = r.text()
    ref = r.text()
    r.text()
    footprint = r.text()
    devices = []
    for _ in range(r.u16()):
        r.expect(DEVICE)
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
    return Package(name, library, ref, footprint, devices)


def _symbol_graphic(r: LReader, t: int, name: str) -> Graphic:
    """Global, port and off-page symbols: name, library, color, primitives, box, pins."""
    r.record()
    r.text()
    r.text()
    r.p += 4
    prims = _prims(r)
    x1, y1, x2, y2 = (r.i16() for _ in range(4))
    g = Graphic(t, name, name, 0, 0, x2 - x1, y2 - y1, primitives=prims)
    g.props["pins"] = _pins(r)
    for _ in range(r.u16()):
        _display(r, [])
    return g


PART_CELL = 6


def _entry_at(r: LReader, q: int) -> bool:
    """Does a cache entry (name, item count, first library path) start at q?"""
    b = r.b
    if not r.is_text(q):
        return False
    q2 = q + 3 + struct.unpack_from("<H", b, q)[0]
    if q2 + 4 > len(b) or not 0 < struct.unpack_from("<H", b, q2)[0] < 64:
        return False
    return r.is_text(q2 + 2)


def _next_entry(r: LReader, start: int) -> int:
    for q in range(start, len(r.b) - 6):
        if _entry_at(r, q) and _typed(r, q):
            return q
    return len(r.b)


def _typed(r: LReader, q: int) -> bool:
    """Is what looks like an entry at q followed by its library, times and type, the type again on its
    record? The last bytes of a skipped entry can look like a name of one letter just before the next."""
    b = r.b
    q += 3 + struct.unpack_from("<H", b, q)[0] + 2              # the name and the count
    q += 3 + struct.unpack_from("<H", b, q)[0] + 8              # the library and two times
    return q + 2 < len(b) and struct.unpack_from("<H", b, q)[0] == b[q + 2]


def cache(data: bytes, strings: list[str], warnings: list[str], major: int = 2):
    parts: dict[tuple[str, str], LibPart] = {}
    packages: dict[tuple[str, str], Package] = {}
    symbols: dict[str, Graphic] = {}
    r = LReader(data, 4, major)
    if len(data) <= 10:
        return parts, packages, symbols
    while r.p < len(data) - 6:
        if not _entry_at(r, r.p):
            r.p = _next_entry(r, r.p + 1)
            continue
        name = r.text()
        for _ in range(r.u16()):
            start = r.p
            t = 0
            try:
                r.text()           # library
                r.p += 8
                t = r.u16()
                start = r.p
                if t == LIBRARY_PART:
                    part = _library_part(r, strings)
                    parts[(part.name, part.library)] = part
                elif t == PACKAGE:
                    pkg = _package(r)
                    packages[(pkg.name, pkg.library)] = pkg
                elif t in (GLOBAL_SYMBOL, PORT_SYMBOL, OFFPAGE_SYMBOL):
                    symbols.setdefault(name, _symbol_graphic(r, t, name))
                elif t == PART_CELL:
                    # Not needed, but read to its end: the names in it look like an entry, which
                    # would swallow the first package after the last cell.
                    r.record()
                    r.text()
                    r.text()
                    views = r.u16()
                    for _ in range(views):
                        r.text()
                else:              # title blocks: not needed, skipped
                    r.p = _next_entry(r, start + 1)
                    break
            except (DsnError, struct.error, IndexError) as exc:
                warnings.append(f"cache entry {name!r} (type {t}) unreadable: {exc}")
                r.p = _next_entry(r, start + 1)
                break
    return parts, packages, symbols


def _graphic_inst(r: LReader, strings: list[str], kind: int, tail: int | None) -> Graphic:
    kind = r.b[r.p] if kind < 0 else kind
    pairs = r.record()[1]
    name_idx = r.u16()
    r.u16()
    r.u32()
    symbol = r.text()
    r.u32()
    _ly, _lx, h, w, x, y = (r.i16() for _ in range(6))
    r.u8()
    orient = r.u8()
    r.p += 2
    display = [_display(r, strings) for _ in range(r.u16())]
    prims: list[Primitive] = []
    if tail == ERC_MARK:            # its symbol type, then the message, the object and the place
        if r.u8() == ERC_SYMBOL:
            for _ in range(3):
                r.text()
        else:
            r.p += 5
    elif tail is None:              # a free graphic: its drawing follows when the flag is 2
        if r.u8() == 0x02:
            r.record()
            r.text()
            r.text()
            r.p += 4
            prims = _prims(r)
            if r.major > 1:
                r.p += 8
    elif tail > 0:
        r.p += tail
    name = strings[name_idx] if 0 < name_idx < len(strings) else ""
    g = Graphic(kind, symbol, name, x, y, w, h, rotation=orient & 3, mirror=bool(orient & 4),
                primitives=prims, props=_props(pairs, strings))
    g.props["display"] = display
    return g


def page(data: bytes, strings: list[str], warnings: list[str], major: int = 2) -> Page:
    from .dsn import PAGE
    r = LReader(data, 0, major)
    r.expect(PAGE)
    name = r.text()
    r.text()
    settings = r.p
    r.p += 156
    width, height = struct.unpack_from("<II", data, settings + 24)
    titles = [_graphic_inst(r, strings, TITLE_BLOCK, _TAIL[TITLE_BLOCK]) for _ in range(r.u16())]
    for _ in range(r.u16()):
        r.p += 4
        r.text()
    for _ in range(r.u16()):       # buses: net id, name (often empty), the ids of the member nets
        r.p += 4
        r.text()
        members = r.u16()          # on its own line: "r.p += 4 * r.u16()" would take r.p before the count is read
        r.p += 4 * members
    nets: dict[int, list[str]] = {}
    for _ in range(r.u16()):
        n = r.text()
        nets.setdefault(r.u32(), []).append(n)
    wires = []
    for _ in range(r.u16()):
        t = r.b[r.p]
        r.expect(WIRE_SCALAR, WIRE_BUS)
        wid = r.u32()
        net = r.u32()
        r.u32()
        x1, y1, x2, y2 = (r.i32() for _ in range(4))
        r.u8()
        aliases = []
        for _ in range(r.u16()):
            r.record()
            ax, ay = r.i32(), r.i32()
            r.u32()
            rot = r.u32()
            r.u32()
            aliases.append((r.text(), ax, ay, rot & 3))
        for _ in range(r.u16()):
            _display(r, strings)
        wires.append(Wire(wid, net, x1, y1, x2, y2, t == WIRE_BUS, aliases))
    instances = []
    blocks = []
    for _ in range(r.u16()):
        start = r.p
        drawn = r.b[r.p] == DRAWN_INSTANCE
        pairs = r.expect(PLACED_INSTANCE, DRAWN_INSTANCE)
        r.u16()
        lib_idx = r.u16()
        r.u32()
        symbol = r.text()
        dbid = r.u32()
        r.p += 8
        x, y = r.i16(), r.i16()
        r.u8()
        orient = r.u8()
        r.p += 2
        display = [_display(r, strings) for _ in range(r.u16())]
        r.u8()
        block = _library_part(r, strings) if drawn else None    # a block carries its own drawing
        ref = r.text()
        value_idx = r.u32()
        r.p += 4
        pins = []
        for _ in range(r.u16()):
            r.expect(PIN_INSTANCE, BUS_PIN_INSTANCE)
            idx = abs(r.i16())          # negative on a pin marked "no connect"
            px, py = r.i16(), r.i16()
            wire = r.u32()
            r.p += 4
            for _ in range(r.u16()):    # its own displayed properties: a pin number moved by hand
                _display(r, strings)
            pins.append((idx, px, py, wire))
        if block is not None:
            blocks.append(Block(ref, strings[value_idx] if value_idx < len(strings) else "",
                                x, y, orient, _props(pairs, strings), block, pins))
            continue
        package = r.text()
        unit = r.u16() + 1
        instances.append(Instance(ref, strings[value_idx] if value_idx < len(strings) else "",
                                  symbol, strings[lib_idx] if lib_idx < len(strings) else "",
                                  package, x, y, orient, _props(pairs, strings), display, pins, dbid, unit,
                                  (start, r.p)))
    ports = [_graphic_inst(r, strings, PORT, _TAIL[PORT]) for _ in range(r.u16())]
    globs = [_graphic_inst(r, strings, GLOBAL, _TAIL[GLOBAL]) for _ in range(r.u16())]
    offs = [_graphic_inst(r, strings, OFFPAGE, _TAIL[OFFPAGE]) for _ in range(r.u16())]
    # ERC objects: no-connect markers, and the markers Capture's ERC leaves on a problem (symbol "ERC")
    ncs = [(g.x, g.y) for g in (_graphic_inst(r, strings, -1, ERC_MARK) for _ in range(r.u16()))
           if g.symbol.upper() != "ERC"]
    entries = []
    for _ in range(r.u16()):
        r.expect(BUS_ENTRY)
        r.u32()
        entries.append(tuple(r.i32() for _ in range(4)))
        r.p += 8
    graphics = [_graphic_inst(r, strings, -1, None) for _ in range(r.u16())]
    if len(data) - r.p not in (0, 2, 4):
        warnings.append(f"page {name!r}: {len(data) - r.p} bytes left unread")
    return Page(name, width, height, nets, wires, instances, ports, globs, offs, ncs, entries, graphics, titles, blocks)


def size_from_symbols(pages: list[Page], symbols: dict[str, Graphic]) -> None:
    """Give placed globals, ports and off-page connectors the size of their symbol.

    Where the newer layout stores the symbol's height and width, some designs in
    this one store the placed box with its text, in page coordinates; the symbol
    drawn in the cache always has its own box, so that one is used.
    """
    for page in pages:
        for g in page.globals + page.ports + page.offpage:
            sym = symbols.get(g.symbol)
            if sym is not None and (sym.w or sym.h):
                g.w, g.h = sym.w, sym.h
