"""Read an OrCAD Layout board (.MAX, Layout 9.x).

No specification of the format is public. The layout below was worked out
against a real design whose Gerbers, drill tape and insertion report were at
hand: every pad of every part lands on its Gerber flash, every via on its
drill hit, and the outline matches Layout's own statistics.

The file is a flat run of records, each a little-endian u16 type, a u16
length and that many bytes. Records of type 5 are strings; the strings just
before a record are its names (a part's reference, package and value). The
other types, in file order:

  1 header ("OrCAD INC., Layout Database V9.x")   11 net
  2 board settings, 3 route strategies            12 track (a polyline)
  6 layer                                         13 obstacle (outline, copper
  7 padstack                                         area, silk, place outline)
  8 footprint (library ones and one per part)     14 text
  9 package (Capture part, its pin names)         24 Gerber aperture
 10 component

Coordinates are in database units, absolute and y up, as in the Gerbers: 1/30 mil
by default, 1/60 mil on boards set to the finer resolution (the design record
says which); read() brings every board to 1/30 mil.
Footprint, obstacle and text coordinates owned by a part are local to its
origin (pin 1, usually), turned counter-clockwise by the part's rotation;
a part on the bottom has its own copy of the footprint already mirrored,
with the "-M" padstacks. Padstack sizes are half widths. Angles are 1/60
degree. An obstacle or text belongs to part i when its parent field is
-(i + 1), to footprint j when it is j + 1, and to the board when it is 0.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

from ..errors import ToolInputError

UNITS_PER_MIL = 30
MM_PER_UNIT = 0.0254 / UNITS_PER_MIL

ARC_CW = 0x100000          # the vertex is the centre of a clockwise arc
ARC_CCW = 0x200000         # ... of a counter-clockwise one (a full circle when the ends meet)

# obstacle kinds
OB_BOARD_OUTLINE = 4
OB_COPPER_AREA = 1
OB_COPPER_POUR = 18
OB_DETAIL = 7
OB_PLACE_OUTLINE = 10
OB_FREE = 0

SHAPES = {1: "round", 2: "square", 3: "oblong", 4: "rect"}


@dataclass
class PadShape:
    w: int                  # half sizes
    h: int
    shape: int
    rot: float              # degrees


@dataclass
class Padstack:
    name: str
    layers: dict[str, PadShape]
    drill: int              # diameter, 0 when not drilled


@dataclass
class FootprintPin:
    name: str
    x: int
    y: int
    padstack: int           # index into Layout.padstacks


@dataclass
class Footprint:
    name: str
    pins: list[FootprintPin]


@dataclass
class Component:
    index: int
    reference: str
    package: str
    value: str
    x: int                  # origin, absolute
    y: int
    rotation: float
    footprint: int
    bottom: bool = False


@dataclass
class Vertex:
    x: int
    y: int
    width: int
    layer: str
    via: int                # 1-based padstack of a via at this vertex, 0 for none


@dataclass
class Track:
    net: str
    vertices: list[Vertex]


@dataclass
class Obstacle:
    kind: int
    layer: str              # "" for all layers
    net: str
    parent: int
    width: int
    points: list[tuple[int, int, int]]   # x, y, arc flag (centre vertices carry it)
    clearance: int = 0


@dataclass
class Text:
    kind: int               # 0 free, 1 reference, 2 footprint name, 3 package, 7 value
    layer: str
    parent: int
    text: str
    x: int                  # lower-left of the unrotated text
    y: int
    height: int
    stroke: int
    rotation: float


@dataclass
class Layout:
    path: Path
    version: str
    layers: list[str]
    nets: list[str]
    padstacks: list[Padstack]
    footprints: list[Footprint]
    components: list[Component]
    tracks: list[Track]
    obstacles: list[Obstacle]
    texts: list[Text]
    warnings: list[str] = field(default_factory=list)
    spacing: dict[str, int] = field(default_factory=dict)   # copper layer -> smallest spacing rule
    net_widths: dict[str, tuple[int, int, int]] = field(default_factory=dict)  # net -> min, typical, max
    planes: dict[str, str] = field(default_factory=dict)    # plane layer -> the net that fills it

    def outline(self) -> Obstacle | None:
        return next((o for o in self.obstacles if o.kind == OB_BOARD_OUTLINE), None)

    def library_footprint(self, comp: Component) -> int | None:
        """The library footprint a part's own copy was made from, by name."""
        name = self.footprints[comp.footprint].name
        suffix = "_" + comp.reference
        if name.endswith(suffix):
            base = name[: -len(suffix)]
            for i, f in enumerate(self.footprints):
                if f.name == base:
                    return i
        return None

    def owned(self, items, comp: Component):
        """Obstacles or texts of a part: its own, else those of its footprint."""
        own = [o for o in items if o.parent == -(comp.index + 1)]
        if own:
            return own
        fp = comp.footprint + 1
        return [o for o in items if o.parent == fp]


def _records(data: bytes):
    p = 0
    names: list[str] = []
    while p + 4 <= len(data):
        t, n = struct.unpack_from("<HH", data, p)
        body = data[p + 4:p + 4 + n]
        if t == 5:
            names.append(body.split(b"\0")[0].decode("cp1252", "replace"))
        else:
            yield t, names, body
            names = []
        p += 4 + n
    if p != len(data):
        raise ToolInputError("The .MAX file ends in the middle of a record: truncated or not a Layout board.")


def read(path: str | Path) -> Layout:
    path = Path(path)
    data = path.read_bytes()
    if b"Layout Database" not in data[:64]:
        raise ToolInputError(f"{path.name} is not an OrCAD Layout board (.MAX).",
                             remedy="Pass the .MAX that OrCAD Layout saved.")
    version = data[4:4 + data[2]].split(b"\0")[0].decode("ascii", "replace")
    recs = list(_records(data))
    layers = [names[0] if names else "" for t, names, _ in recs if t == 6]
    layer_of = lambda i: layers[i] if 0 < i < len(layers) else ""  # noqa: E731
    nets = [names[0] if names else f"N{i}" for i, (t, names, _) in enumerate(r for r in recs if r[0] == 11)]
    net_of = lambda i: nets[i - 1] if 0 < i <= len(nets) else ""  # noqa: E731
    spacing = {}
    for t, names, b in recs:
        # A layer: names, then six spacings (track, via and pad against each other) from byte 16.
        if t == 6 and names and len(b) >= 40:
            rules = [v for v in struct.unpack_from("<6i", b, 16) if v > 0]
            if rules:
                spacing[names[0]] = min(rules)
    net_widths = {}
    plane_nets = []
    for (t, names, b), name in zip((r for r in recs if r[0] == 11), nets):
        if len(b) >= 26:
            net_widths[name] = struct.unpack_from("<h2xh2xh", b, 16)
        if len(b) >= 42 and b[41] & 0x10:      # the net is a plane net
            plane_nets.append(name)
    planes = _planes([names for t, names, _ in recs if t == 6], plane_nets)

    padstacks = []
    for t, names, b in recs:
        if t != 7:
            continue
        shapes, drill = {}, 0
        for k in range(1, len(layers)):
            o = 36 + 24 * (k - 1)
            if o + 24 > len(b):
                break
            w, h, _w2, _h2, _a, shape, rot = struct.unpack_from("<5iHH", b, o)
            if not (w or h):
                continue
            if layers[k] == "DRILL":
                drill = 2 * w
            else:
                shapes[layers[k]] = PadShape(w, h, shape, rot / 60)
        padstacks.append(Padstack(names[0] if names else "", shapes, drill))

    footprints = []
    for t, names, b in recs:
        if t != 8:
            continue
        count = (len(b) - 52) // 20
        pins = []
        for k in range(count):
            _pid, x, y, ps, _fl = struct.unpack_from("<I2iII", b, 52 + 20 * k)
            pin_name = names[k + 1] if k + 1 < len(names) else str(k + 1)
            pins.append(FootprintPin(pin_name, x, y, (ps & 0xFFFF) - 1))
        footprints.append(Footprint(names[0] if names else "", pins))

    components = []
    for t, names, b in recs:
        if t != 10:
            continue
        v = struct.unpack_from("<4sI6i7I", b, 0)
        ref, pkg, val = (list(names) + ["", "", ""])[:3]
        fp = (v[9] >> 16) - 1
        c = Component(len(components), ref, pkg, val, v[6], v[7], (v[11] & 0xFFFF) / 60, fp)
        if 0 <= fp < len(footprints):
            sides = {side for pin in footprints[fp].pins if 0 <= pin.padstack < len(padstacks)
                     for side in [_side(padstacks[pin.padstack])] if side}
            c.bottom = sides == {"B"}
        components.append(c)

    tracks = []
    for t, names, b in recs:
        if t != 12:
            continue
        net = struct.unpack_from("<H", b, 28)[0]
        n = struct.unpack_from("<H", b, 34)[0]
        verts = []
        for k in range(n):
            o = 36 + 20 * k
            x, y, w = struct.unpack_from("<3i", b, o)
            flag, layer = b[o + 12], b[o + 13]
            verts.append(Vertex(x, y, w, layer_of(layer), flag))
        tracks.append(Track(net_of(net), verts))

    obstacles = []
    for t, names, b in recs:
        if t != 13:
            continue
        n = struct.unpack_from("<H", b, 46)[0]
        pts = []
        for k in range(n):
            x, y, _a, flag, _b = struct.unpack_from("<5i", b, 52 + 20 * k)
            pts.append((x, y, flag if flag in (ARC_CW, ARC_CCW) else 0))
        obstacles.append(Obstacle(
            kind=b[33], layer=layer_of(b[32]), net=net_of(struct.unpack_from("<H", b, 38)[0]),
            parent=struct.unpack_from("<h", b, 40)[0], width=struct.unpack_from("<i", b, 24)[0],
            points=pts, clearance=struct.unpack_from("<i", b, 48)[0]))

    texts = []
    for t, names, b in recs:
        if t != 14:
            continue
        w, h, x, y = struct.unpack_from("<4i", b, 24)
        rot, parent = struct.unpack_from("<Hh", b, 44)
        texts.append(Text(kind=b[53], layer=layer_of(b[52]), parent=parent,
                          text=b[55:].split(b"\0")[0].decode("cp1252", "replace"),
                          x=x, y=y, height=h, stroke=w, rotation=rot / 60))

    board = Layout(path, version, layers, nets, padstacks, footprints, components, tracks, obstacles, texts,
                   spacing=spacing, net_widths=net_widths, planes=planes)
    units = _units_per_mil(recs)
    if units != UNITS_PER_MIL:
        _rescale(board, UNITS_PER_MIL / units)
    return board


def _units_per_mil(recs) -> int:
    """Database units per mil, from the design record (type 2): 30, or 60 at the finer resolution."""
    for t, _, b in recs:
        if t == 2 and len(b) >= 76:
            units = struct.unpack_from("<i", b, 72)[0]
            if units in (10, 15, 20, 30, 60, 120):
                return units
            break
    return UNITS_PER_MIL


def _rescale(board: Layout, k: float) -> None:
    """Every length on the board times k: positions, sizes, widths, drills, clearances, spacings."""
    for ps in board.padstacks:
        ps.drill *= k
        for shape in ps.layers.values():
            shape.w *= k
            shape.h *= k
    for f in board.footprints:
        for pin in f.pins:
            pin.x *= k
            pin.y *= k
    for c in board.components:
        c.x *= k
        c.y *= k
    for t in board.tracks:
        for v in t.vertices:
            v.x *= k
            v.y *= k
            v.width *= k
    for o in board.obstacles:
        o.width *= k
        o.clearance *= k
        o.points = [(x * k, y * k, flag) for x, y, flag in o.points]
    for t in board.texts:
        t.x *= k
        t.y *= k
        t.height *= k
        t.stroke *= k
    board.spacing = {n: v * k for n, v in board.spacing.items()}
    board.net_widths = {n: tuple(v * k for v in w) for n, w in board.net_widths.items()}


def _planes(layer_names: list[list[str]], plane_nets: list[str]) -> dict[str, str]:
    """Which net fills each plane layer.

    A layer is a plane when its third name is PLANE; a net is a plane net when
    flagged so. Layout joins them by the plane's net, which the file does not
    keep beside the layer: a plane takes the plane net of its own name (GND ->
    GND) and the rest go to the remaining planes in layer order.
    """
    layers = [n[0] for n in layer_names if len(n) >= 3 and n[2].upper() == "PLANE"]
    out: dict[str, str] = {}
    free = list(plane_nets)
    for layer in layers:
        same = next((n for n in free if n.upper() == layer.upper()), None)
        if same:
            out[layer] = same
            free.remove(same)
    for layer in layers:
        if layer not in out and free:
            out[layer] = free.pop(0)
    return out


def _side(ps: Padstack) -> str:
    top = any(k in ps.layers for k in ("TOP", "SMTOP"))
    bottom = any(k in ps.layers for k in ("BOTTOM", "SMBOT"))
    if ps.drill or (top and bottom):
        return ""
    return "T" if top else "B" if bottom else ""


def find_board(dsn_path: Path) -> Path | None:
    """The Layout board beside a Capture design: same name first, never a backup copy."""
    folder = dsn_path.parent
    boards = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".max"]
    same = [p for p in boards if p.stem.lower() == dsn_path.stem.lower()]
    if same:
        return same[0]
    real = [p for p in boards if not p.stem.lower().startswith(("backup", "copia", "copy"))]
    return real[0] if len(real) == 1 else None
