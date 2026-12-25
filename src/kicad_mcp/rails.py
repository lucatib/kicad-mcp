"""Lay a sheet out the way circuits are read: supplies up, ground down, signal left to right.

`auto_layout_schematic(mode="rails")`. The sheet is split into stages: the
parts joined by signal nets, cut at the hubs (connectors and large ICs),
which stand alone. In a stage

- parts that carry the signal (transistors, small ICs, parts in series) sit in
  columns around the one with most pins, each level with the pin it hangs on;
- a two-pin part from a signal to a supply stands upright above its stage, the
  supply pin on top; one to ground stands upright below it, ground at the foot;
- a part between supply and ground (decoupling) stands upright on its own.

A supply or ground is drawn as a power symbol on each pin, never as a label;
PWR_FLAGs stand together, each on a symbol of its own.

It is a preference: a part whose pins cannot face up and down keeps its angle.

Drawn wiring is first turned into a name on each pin, then each stage is wired
again; a name stays wherever stages meet. Frames (closed rectangles holding
parts) are redrawn round the same parts, and no stage joins two of them.

`blocks` names the frames instead: one titled frame per block, in place of the
old ones, tiling the sheet in the order given.

`wiring.verify_and_write` proves the result with kicad-cli before anything is
written.
"""

from __future__ import annotations

import copy
import math
import re
import uuid
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from fnmatch import fnmatchcase
from pathlib import Path

from . import moves as moves_mod
from . import sexpr, tidy, wiring
from .circuit import _POWER, natural_key
from .editor import SchematicEditor, _bounds, _embedded_definitions, _local_points, _placed_unit, _reference
from .errors import ToolInputError
from .explain import _GROUND, _last, volts
from .generator import GRID, PlacedSymbol, _stock_power
from .moves import LABEL_SIDE, Move

HUB_PINS = 12       # an IC this large is a stage of its own, joined to the others by name
BUSY_NET = 8        # a net on more pins than this ties no stage together
CHAR = wiring.TEXT_WIDTH
SYMBOL = 2.54       # length of a power symbol, before its name
FLAG_UP, FLAG_DOWN = 7.62, 7.62  # room above and below the point where a flag meets its supply
LEAD = 5.08         # from a part to the upright ones beside it
CLEAR = 5.08        # between stages, and from a frame to its parts
TITLE = 7.62        # room for a frame's title
TITLE_SIZE = 3.0    # the text of a block's title
TITLE_CHAR = 2.8    # and its width per character
OTHER = "Other parts"
TEMP = "LAYOUT_TMP_"
CONNECTOR = re.compile(r"^(J|P|CN|CON|X)\d", re.I)
CRYSTAL = re.compile(r"crystal|resonator|oscillator", re.I)  # often X1 too

# Supplies whose name states no voltage, and names that state one but are signals about a supply.
_BIAS = re.compile(r"^V(?:BIAS|REF|COM|MID|AA|PP|IO|CORE)(?:[_+\-\d]\w*)?$", re.I)
_ABOUT = re.compile(r"_(?:N?EN|ON|OFF|OK|PG|PGOOD|FB|SENSE|SNS|ADC|DET|MON|CTRL|FAULT)$", re.I)
_VOLTAGE = re.compile(r"^[+-]?\d+(?:[.V]\d+)?V?$", re.I)

Box = tuple[float, float, float, float]


# --- what a net is ---------------------------------------------------------


def rail(net: str | None, power_nets=()) -> str | None:
    """"up" for a supply, "down" for ground or a negative supply, None for a signal."""
    if not net:
        return None
    name = _last(net).rstrip("?")  # a "?" marks a net nobody measured
    if _GROUND.match(name):
        return "down"
    if _ABOUT.search(name) and net not in power_nets:
        return None
    level = volts(name)
    if net in power_nets or _POWER.match(name) or _BIAS.match(name) or (level is not None and re.match(r"[+\-V\d]", name, re.I)):
        return "down" if level is not None and level < 0 else "up"
    return None


def power_symbol(index, name: str) -> tuple[str, str]:
    """The library symbol that draws the supply `name`, and the net name it carries.

    A bare voltage takes the library's name for it: 5V is drawn, and called, +5V.
    Any other supply keeps its name, on the symbol of its voltage where there is one.
    """
    core = name.rstrip("?")
    if _stock_power(index, core):
        return f"power:{core}", name
    level = volts(core)
    if level is not None:
        plain = f"{abs(level):g}"
        whole, _, part = plain.partition(".")
        sign = "-" if level < 0 else "+"
        for stock in (f"{sign}{whole}V{part or 0}" if part else f"{sign}{plain}V", f"{sign}{plain}V"):
            if _stock_power(index, stock):
                return f"power:{stock}", stock + name[len(core):] if _VOLTAGE.match(core) else name
    return "power:GND" if rail(core) == "down" else "power:VCC", name


# --- parts -----------------------------------------------------------------


@dataclass
class Item:
    node: list
    old: PlacedSymbol
    nets: dict[str, str | None]          # pin number -> net
    role: str = "main"                   # main, up, down, decoupling, hub
    signal: str | None = None            # the signal net of an upright part
    home: tuple[float, float] = (0.0, 0.0)  # where it was drawn, which says whose frame it is in
    power: dict[str, str] = field(default_factory=dict)  # pin number -> name of the power symbol on it
    at: PlacedSymbol | None = None       # where it goes
    box: Box = (0.0, 0.0, 0.0, 0.0)      # what it takes there, fields and names included


@dataclass
class Stage:
    items: list[Item]
    frame: int | None = None
    box: Box = (0.0, 0.0, 0.0, 0.0)
    inside: set[str] = field(default_factory=set)  # signal nets drawn as wires in this stage
    notes: list = field(default_factory=list)      # texts that go under it


def _classify(item: Item, power_nets) -> None:
    pins = item.old.pins
    if CONNECTOR.match(item.old.reference) and not CRYSTAL.search(item.old.lib_id) or len(pins) >= HUB_PINS:
        item.role = "hub"
        return
    if len(pins) != 2:
        return
    kinds = [rail(item.nets.get(p.number), power_nets) for p in pins]
    if set(kinds) == {"up", "down"}:
        item.role = "decoupling"
    elif kinds.count(None) == 1:
        item.role = next(k for k in kinds if k)
        item.signal = item.nets.get(pins[kinds.index(None)].number)


def _turned(old: PlacedSymbol, pin, way: tuple[int, int]) -> PlacedSymbol:
    """The part turned so that `pin` points `way`, at the origin; at its own angle if it cannot."""
    for angle in (old.angle % 360, 0, 90, 180, 270):
        new = replace(old, x=0.0, y=0.0, angle=float(angle))
        dx, dy = new.pin_outward(pin)
        if (round(dx), round(dy)) == way:
            return new
    return replace(old, x=0.0, y=0.0)


def _upright(item: Item, power_nets) -> PlacedSymbol:
    pins = item.old.pins
    top = next((p for p in pins if rail(item.nets.get(p.number), power_nets) == "up"), None)
    if top is not None:
        return _turned(item.old, top, (0, -1))
    foot = next(p for p in pins if rail(item.nets.get(p.number), power_nets) == "down")
    return _turned(item.old, foot, (0, 1))


# --- fields ----------------------------------------------------------------


def _fields(node) -> list:
    """The fields KiCad shows, the reference first."""
    props = [p for p in sexpr.children(node, "property")
             if len(p) > 2 and str(p[2]) and sexpr.child(p, "at") and not wiring._hidden(p)]
    return sorted(props, key=lambda p: p[1] != "Reference")


def _field_spots(node, placed: PlacedSymbol, body: Box) -> list[tuple[list, tuple[float, float]]]:
    """Fields of a two-pin part, level: right of an upright one, above and below one lying down."""
    props = _fields(node)
    if round(placed.pin_outward(placed.pins[0])[0]) == 0:  # upright
        y = (body[1] + body[3]) / 2 - 1.27 * (len(props) - 1)
        return [(p, (body[2] + 1.27, y + 2.54 * k)) for k, p in enumerate(props)]
    spots = [(p, (body[0], body[1] - 1.905)) for p in props[:1]]
    return spots + [(p, (body[0], body[3] + 1.905 + 2.54 * k)) for k, p in enumerate(props[1:])]


def _write_fields(item: Item, body: Box) -> None:
    turned = round(item.at.angle) % 180 == 90
    way = wiring.drawn_way(item.at, upright=turned)
    for prop, (x, y) in _field_spots(item.node, item.at, body):
        moves_mod._set_at(prop, (round(x, 4), round(y, 4)), 90 if turned else 0)
        effects = sexpr.child(prop, "effects")
        if effects is None:
            effects = sexpr.make("effects", sexpr.make("font", sexpr.make("size", 1.27, 1.27)))
            prop.append(effects)
        side = sexpr.make("justify", sexpr.sym("left" if way == (1, 0) else "right"))
        old = sexpr.child(effects, "justify")
        if old is None:
            effects.append(side)
        else:
            old[:] = side


# --- room ------------------------------------------------------------------


def _body(embedded, item: Item, placed: PlacedSymbol) -> Box:
    definition = embedded.get(str(sexpr.value(item.node, "lib_name", "") or placed.lib_id))
    pts = _local_points(definition, placed.unit, include_pins=False) if definition is not None else [(0.0, 0.0)]
    return _bounds([placed.to_canvas(x, y) for x, y in pts])


def _join(*boxes: Box) -> Box:
    return (min(b[0] for b in boxes), min(b[1] for b in boxes), max(b[2] for b in boxes), max(b[3] for b in boxes))


def _shift(box: Box, dx: float, dy: float) -> Box:
    return (box[0] + dx, box[1] + dy, box[2] + dx, box[3] + dy)


def _grown(box: Box, x: float, y: float) -> Box:
    return (box[0] - abs(x), box[1] - abs(y), box[2] + abs(x), box[3] + abs(y))


def _extent(embedded, item: Item, placed: PlacedSymbol, inside: set[str]) -> Box:
    """The part with its fields and the names on its pins; `inside` nets get a wire, not a name."""
    body = _body(embedded, item, placed)
    boxes = [body]
    for pin in placed.pins:
        x, y = placed.pin_point(pin)
        dx, dy = (round(v) for v in placed.pin_outward(pin))
        net = item.nets.get(pin.number)
        if name := item.power.get(pin.number):
            long = len(name) * CHAR
            tip = SYMBOL + 1.27 + (long if dx else 1.27)
            half = 1.27 if dx else long / 2
            boxes.append(_grown(_bounds([(x, y), (x + dx * tip, y + dy * tip)]), dy * half, dx * half))
            continue
        room = 0.0 if not net or net in inside else len(_last(net)) * CHAR + 1.27
        boxes.append(_bounds([(x, y), (x + dx * room, y + dy * room)]))
    if len(placed.pins) == 2 and item.role != "hub":
        for prop, (x, y) in _field_spots(item.node, placed, body):
            boxes.append((x, y - 1.27, x + len(str(prop[2])) * CHAR, y + 1.27))
    else:  # it keeps its angle, and its fields their places
        dx, dy = placed.x - item.old.x, placed.y - item.old.y
        for prop in _fields(item.node):
            boxes.append(_shift(wiring.field_box(item.old, prop), dx, dy))
    return _join(*boxes)


# --- stages ----------------------------------------------------------------


def stages(items: list[Item], power_nets=(), group=lambda item: None) -> list[Stage]:
    """Parts joined by signal nets, cut at the hubs and at nets many parts share.

    No stage holds parts of two groups (frames or blocks); a part of none goes
    with the first one it meets. `Stage.frame` is the stage's group.
    """
    on: dict[str, list[Item]] = defaultdict(list)
    count: dict[str, int] = defaultdict(int)
    for item in items:
        for net in item.nets.values():
            if net and rail(net, power_nets) is None:
                count[net] += 1
                if item.role != "hub" and all(o is not item for o in on[net]):
                    on[net].append(item)
    seen: set[int] = set()
    out = []
    for item in items:
        if id(item) in seen:
            continue
        seen.add(id(item))
        mine = group(item)
        members, queue = [item], deque([item] if item.role != "hub" else [])
        while queue:
            for net in queue.popleft().nets.values():
                if not net or rail(net, power_nets) is not None or count[net] > BUSY_NET:
                    continue
                for other in on[net]:
                    theirs = group(other)
                    if id(other) in seen or None not in (mine, theirs) and mine != theirs:
                        continue
                    mine = theirs if mine is None else mine
                    seen.add(id(other))
                    members.append(other)
                    queue.append(other)
        out.append(Stage(members, mine))
    for stage in out:
        uses: dict[str, int] = defaultdict(int)
        for item in stage.items:
            for net in {n for n in item.nets.values() if n and rail(n, power_nets) is None}:
                pins = sum(1 for n in item.nets.values() if n == net)
                uses[net] += 1 if item.role == "hub" else pins
        stage.inside = {n for n, k in uses.items() if k > 1 and count[n] <= BUSY_NET}
    return out


def _distances(mains: list[Item], start: Item, inside: set[str]) -> dict[int, int]:
    far = {id(start): 0}
    queue = deque([start])
    while queue:
        item = queue.popleft()
        nets = {n for n in item.nets.values() if n in inside}
        for other in mains:
            if id(other) not in far and nets & set(other.nets.values()):
                far[id(other)] = far[id(item)] + 1
                queue.append(other)
    return far


def _grid(v: float) -> float:
    return round(round(v / GRID) * GRID, 4)


def _up_to_grid(v: float) -> float:
    return math.ceil(v / GRID - 1e-6) * GRID


def _put(embedded, item: Item, turned: PlacedSymbol, pin, point, inside) -> None:
    """Place the turned part with `pin` at `point`."""
    px, py = turned.pin_point(pin)
    item.at = replace(turned, x=_grid(turned.x + point[0] - px), y=_grid(turned.y + point[1] - py))
    item.box = _extent(embedded, item, item.at, inside)


def _move_item(item: Item, dx: float, dy: float) -> None:
    item.at = replace(item.at, x=_grid(item.at.x + dx), y=_grid(item.at.y + dy))
    item.box = _shift(item.box, dx, dy)


def _beside(embedded, host: Item | None, upright: list[Item], inside, power_nets) -> list[Item]:
    """Stand the parts that hang on `host`'s nets beside it: above it to a supply, below it to ground."""
    box = host.box if host else (0.0, 0.0, 0.0, 0.0)
    edge: dict[tuple[int, str], float] = {}
    for item in sorted(upright, key=lambda i: natural_key(i.old.reference)):
        side = 1
        if host:
            pin = next(p for p in host.at.pins if host.nets.get(p.number) == item.signal)
            side = -1 if host.at.pin_outward(pin)[0] < -0.5 else 1
        joint = next(p for p in item.old.pins if rail(item.nets.get(p.number), power_nets) is None)
        y = _grid(box[1]) - 2 * GRID if item.role == "up" else _grid(box[3]) + 2 * GRID
        _put(embedded, item, _upright(item, power_nets), joint, (0.0, y), inside)
        first = (side, item.role) not in edge
        start = edge.get((side, item.role), (box[2] if side > 0 else box[0]) if host else 0.0)
        gap = LEAD if host or not first else 0.0
        if side > 0:
            _move_item(item, _up_to_grid(start + gap - item.box[0]), 0.0)
        else:
            _move_item(item, -_up_to_grid(item.box[2] - start + gap), 0.0)
        edge[side, item.role] = item.box[2] if side > 0 else item.box[0]
    return upright


def arrange(embedded, stage: Stage, power_nets=()) -> None:
    """Give every part of the stage its place, the stage's corner anywhere."""
    items = stage.items
    inside = stage.inside
    mains = [i for i in items if i.role in ("main", "hub")]
    uprights = [i for i in items if i.role in ("up", "down")]
    for item in items:
        if item.role == "decoupling":
            item.at = _upright(item, power_nets)
            item.box = _extent(embedded, item, item.at, inside)
    if not mains:
        _beside(embedded, None, uprights, inside, power_nets)
        stage.box = _join(*(i.box for i in items))
        return

    # The part with most pins in the middle; among equals, the one nearest to all.
    reach = {id(m): _distances(mains, m, inside) for m in mains}
    anchor = min(mains, key=lambda m: (-len(m.old.pins), max(reach[id(m)].values()), natural_key(m.old.reference)))
    far = reach[id(anchor)]

    hosted: dict[int, list[Item]] = defaultdict(list)
    for item in uprights:  # its one signal net put it in this stage, so some part here is on it
        host = min((m for m in mains if item.signal in m.nets.values()),
                   key=lambda m: (-len(m.old.pins), far.get(id(m), 0), natural_key(m.old.reference)))
        hosted[id(host)].append(item)

    def settle(item: Item) -> list[Item]:
        return [item, *_beside(embedded, item, hosted[id(item)], inside, power_nets)]

    anchor.at = _turned(anchor.old, anchor.old.pins[0], (-1, 0)) if len(anchor.old.pins) == 2 else \
        replace(anchor.old, x=0.0, y=0.0)
    anchor.box = _extent(embedded, anchor, anchor.at, inside)
    middle = _join(*(i.box for i in settle(anchor)))
    edges = {-1: middle, 1: middle}
    side_of = {id(anchor): 0}
    # Room for the names that will be written; a wire drawn without one needs none.
    gap = min(30.48, max((len(_last(n)) for n in inside if not _last(n).startswith(TEMP)), default=0) * CHAR + LEAD)
    for depth in range(1, max(far.values(), default=0) + 1):
        columns: dict[int, list] = {-1: [], 1: []}
        for item in mains:
            if far.get(id(item)) != depth:
                continue
            links = [(near, pin, near.nets[pin.number]) for near in mains if far.get(id(near)) == depth - 1
                     for pin in near.at.pins
                     if near.nets.get(pin.number) in inside and near.nets[pin.number] in item.nets.values()]
            near, pin, net = min(links, key=lambda k: (k[0].at.pin_point(k[1])[1], natural_key(k[1].number)))
            side = side_of[id(near)] or (-1 if near.at.pin_outward(pin)[0] < -0.5 else 1)
            side_of[id(item)] = side
            columns[side].append((near.at.pin_point(pin)[1], natural_key(item.old.reference), item, net))
        for side, column in columns.items():
            if not column:
                continue
            column.sort(key=lambda k: (k[0], k[1]))
            groups, floor, slip = [], None, 0.0
            for wanted, _, item, net in column:
                own = next(p for p in item.old.pins if item.nets.get(p.number) == net)
                turned = _turned(item.old, own, (-side, 0)) if len(item.old.pins) == 2 else \
                    replace(item.old, x=0.0, y=0.0)
                _put(embedded, item, turned, own, (0.0, wanted), inside)
                group = settle(item)
                box = _join(*(i.box for i in group))
                down = 0.0 if floor is None else max(0.0, _up_to_grid(floor + 2.54 - box[1]))
                for i in group:
                    _move_item(i, 0.0, down)
                floor = box[3] + down
                slip += down
                groups.append(group)
            lift = _grid(slip / len(groups))  # share the crowding between those above and those below
            whole = _join(*(i.box for g in groups for i in g))
            dx = _up_to_grid(edges[side][2] + gap - whole[0]) if side > 0 else \
                -_up_to_grid(whole[2] - edges[side][0] + gap)
            for group in groups:
                for i in group:
                    _move_item(i, dx, -lift)
            edges[side] = _join(*(i.box for g in groups for i in g))
    stage.box = _join(*(i.box for i in items))


# --- from drawn wires to names, and frames ----------------------------------


def _value(symbol) -> str | None:
    return next((str(p[2]) for p in sexpr.children(symbol, "property") if p[1] == "Value"), None)


def detach(editor, index, geom: tidy.SheetGeometry, netlist: dict) -> tuple[dict, set[str], dict]:
    """Turn every drawn piece of wiring into its name on each pin it reaches.

    Returns the netlist with a name for the nets that had none, those names, and
    the PWR_FLAGs taken off: net name -> library symbol, None for a label.
    """
    tree = editor.tree
    embedded = _embedded_definitions(tree)
    if sexpr.child(tree, "bus") or sexpr.child(tree, "bus_entry"):
        raise ToolInputError("This sheet has buses, which mode='rails' does not lay out.",
                             remedy="Use move_symbols, or mode='grid'.")
    if sexpr.child(tree, "sheet"):
        raise ToolInputError("This sheet has sub-sheets, which mode='rails' does not lay out.",
                             remedy="Run it on the sub-sheets, or use move_symbols here.")
    power: dict[tuple, list] = {}
    flags: dict[tuple, list] = {}
    for symbol in sexpr.children(tree, "symbol"):
        if not (_reference(symbol) or "").startswith("#"):
            continue
        placed = _placed_unit(index, embedded, symbol)
        for pin in placed.pins if placed else []:
            at = tidy._key(placed.pin_point(pin))
            (power if placed.reference.startswith("#PWR") else flags).setdefault(at, []).append(symbol)
    flagged: dict[str, str | None] = {}
    netlist = copy.deepcopy(netlist)
    names: set[str] = set()
    pieces: dict[int, list] = defaultdict(list)
    for w in geom.wires:
        pieces[w.piece].append(w)
    junctions = {tidy._key(sexpr.values(j, "at")): j for j in sexpr.children(tree, "junction")}
    gone: set[int] = set()
    builder = editor._builder()
    copies = []
    on_parts = {p for p, _ in geom.pins.values()}
    for p, nodes in flags.items():  # a flag standing on its own supply symbol or label
        if p in on_parts or geom.pieces_at(p):
            continue
        partners = power.get(p, [])
        names_here = [lab for lab in geom.labels if lab.at == p and lab.kind == "label"]
        flagged.update({_value(s): str(sexpr.value(s, "lib_id")) for s in partners})
        flagged.update({lab.text: None for lab in names_here})
        if partners or names_here:
            gone |= {id(n) for n in nodes + partners} | {id(lab.node) for lab in names_here}
    for wires in pieces.values():
        def on(p, wires=wires) -> bool:
            return any(w.touches(p) for w in wires)

        pins = {p: way for p, way in geom.pins.values() if on(p)}
        if not pins:
            continue
        symbols = [s for p, nodes in power.items() if on(p) for s in nodes]
        labels = [lab for lab in geom.labels if on(lab.at)]
        gone |= {id(w.node) for w in wires} | {id(s) for s in symbols} | {id(lab.node) for lab in labels}
        gone |= {id(j) for p, j in junctions.items() if on(p)}
        texts: dict = {}
        for lab in labels:
            texts.setdefault((lab.kind, lab.text), lab.node)
        values = {}
        for s in symbols:
            values[(str(sexpr.value(s, "lib_id")), _value(s))] = s
        hanging = [s for p, nodes in flags.items() if on(p) for s in nodes]
        if hanging:
            name = next(((value, lib_id) for lib_id, value in values), None) or \
                next(((text, None) for kind, text in texts if kind == "label"), None)
            if name is None:
                raise ToolInputError("A PWR_FLAG hangs on a net without a local name, which mode='rails' cannot redraw.",
                                     remedy="Name the net with a label or a power symbol, or use move_symbols.")
            flagged[name[0]] = name[1]
            gone |= {id(s) for s in hanging}
        if not texts and not values:  # KiCad's own name: give it one to be wired by
            name = f"{TEMP}{len(names)}"
            names.add(name)
            for net in netlist["nets"]:
                if net["name"] == wires[0].net:
                    net["name"] = f"/{name}"
            texts[("label", name)] = None
        wanted = [("power", k) for k in values] + [("text", k) for k in texts]
        for k, (p, way) in enumerate(pins.items()):
            angle, justify = LABEL_SIDE.get(way, (0, ["left", "bottom"]))
            for sort, what in wanted if k == 0 else wanted[:1]:  # one name joins them all; any other goes on once
                if sort == "power":
                    builder.add_power_symbol(index, what[0], p, way, value=what[1], level_value=True)
                elif what[0] == "label":
                    builder.add_label(what[1], p, angle, justify)
                else:
                    node = copy.deepcopy(texts[what])
                    moves_mod._set_at(node, p, angle)
                    sexpr.child(sexpr.child(node, "effects"), "justify")[1:] = [sexpr.sym(justify[0])]
                    copies.append(node)
    tree[:] = [n for n in tree if id(n) not in gone]
    builder._labels += copies
    editor._merge(builder)
    return netlist, names, flagged


def draw_supplies(editor, index, geom: tidy.SheetGeometry, netlist: dict) -> dict[str, tuple[str, str]]:
    """Put a power symbol in place of every label that names a supply or ground on a pin.

    Returns label text -> (library symbol, net name). A name that is already
    another net's stays a label: a power symbol would join the two.
    """
    ways = {p: way for p, way in geom.pins.values()}
    on: dict[str, list] = defaultdict(list)
    for lab in geom.labels:
        if lab.kind != "hierarchical_label" and rail(lab.text):
            on[lab.text].append(lab)
    nets: dict[str, set] = defaultdict(set)
    for net in netlist["nets"]:
        nets[_last(net["name"])].add(net["name"])
    out = {}
    builder = editor._builder()
    gone: set[int] = set()
    for text, labels in on.items():
        lib_id, name = power_symbol(index, text)
        if any(lab.kind == "global_label" for lab in labels):
            name = text  # other sheets call it that
        if any(lab.at not in ways for lab in labels) or (name != text and nets[name]):
            continue
        out[text] = (lib_id, name)
        for at in {lab.at for lab in labels}:
            builder.add_power_symbol(index, lib_id, at, ways[at], value=name, level_value=True)
        gone |= {id(lab.node) for lab in labels}
    editor.tree[:] = [n for n in editor.tree if id(n) not in gone]
    editor._merge(builder)
    return out


def _undriven(items: list[Item], supplies: dict, geom) -> dict[str, str]:
    """The supplies just drawn that no output on the sheet feeds: KiCad's rule check wants a flag on these."""
    driven = {item.nets.get(p.number) for item in items for p in item.old.pins if p.electrical_type == "power_out"}
    driven |= {geom.pin_nets.get(key) for key, (p, _) in geom.pins.items() if p in geom.flag_pins}
    fed = {_last(n) for n in driven if n}
    return {name: lib_id for text, (lib_id, name) in supplies.items() if text not in fed and name not in fed}


def _draw_flags(editor, index, flags: dict[str, str | None], corner) -> None:
    builder = editor._builder()
    x, y = corner[0], corner[1] + FLAG_UP
    for name, lib_id in sorted(flags.items(), key=lambda f: natural_key(f[0])):
        half = _flag_width(name) / 2
        at = (_grid(x + half), _grid(y))
        way = (0, 1) if lib_id and rail(name) == "down" else (0, -1)
        if lib_id:
            builder.add_power_symbol(index, lib_id, at, way, value=name, level_value=True)
        else:
            builder.add_label(name, at)
            way = (0, -1)
        builder.add_power_symbol(index, "power:PWR_FLAG", at, (0, -way[1]), hide_value=True)
        x += 2 * half
    editor._merge(builder)


def _flag_width(name: str) -> float:
    return _up_to_grid((len(name) * CHAR + 2.54) / 2) * 2


def frames(tree) -> list[tuple[list, Box]]:
    """Rectangles drawn on the sheet."""
    out = []
    for node in sexpr.children(tree, "polyline"):
        pts = [(float(p[1]), float(p[2])) for p in sexpr.children(sexpr.child(node, "pts") or [], "xy")]
        if len(pts) == 5 and pts[0] == pts[-1] and len({x for x, _ in pts}) == 2 and len({y for _, y in pts}) == 2:
            out.append((node, _bounds(pts)))
    for node in sexpr.children(tree, "rectangle"):
        a, b = sexpr.values(node, "start"), sexpr.values(node, "end")
        if a and b:
            out.append((node, _bounds([(float(a[0]), float(a[1])), (float(b[0]), float(b[1]))])))
    return out


def _frame_of(p, found) -> int | None:
    """The smallest frame around `p`."""
    holds = [k for k, (_, b) in enumerate(found) if b[0] <= p[0] <= b[2] and b[1] <= p[1] <= b[3]]
    return min(holds, key=lambda k: (found[k][1][2] - found[k][1][0]) * (found[k][1][3] - found[k][1][1]),
               default=None)


def _reframe(node, box: Box) -> None:
    x0, y0, x1, y1 = (round(v, 4) for v in box)
    if node[0] == sexpr.sym("rectangle"):
        sexpr.child(node, "start")[1:3] = [x0, y0]
        sexpr.child(node, "end")[1:3] = [x1, y1]
        return
    corners = [(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)]
    for xy, (x, y) in zip(sexpr.children(sexpr.child(node, "pts"), "xy"), corners):
        xy[1], xy[2] = x, y


def pack(sizes: list[tuple[float, float]], limit: float, gap: float) -> tuple[list[tuple[float, float]], float, float]:
    """Each box as high, then as far left, as those before it allow: corners, then the whole's size."""
    placed: list[Box] = []
    for w, h in sizes:
        spots = []
        for x in {0.0, *(b[2] + gap for b in placed)}:
            if x and x + w > limit:
                continue
            over = sorted((b for b in placed if b[0] < x + w + gap and x < b[2] + gap), key=lambda b: b[1])
            y = 0.0
            for b in over:
                if b[1] >= y + h + gap:
                    break
                y = max(y, b[3] + gap)
            spots.append((y, x))
        y, x = min(spots)
        placed.append((x, y, x + w, y + h))
    return [b[:2] for b in placed], max(b[2] for b in placed), max(b[3] for b in placed)


def _best_pack(sizes, gap, most_wide, aspect):
    """The packing nearest the sheet's proportions."""
    best = None
    total = sum(w + gap for w, _ in sizes)
    widest = max(w for w, _ in sizes)
    for k in range(1, 25):
        got = pack(sizes, max(widest, min(most_wide, total * k / 24)), gap)
        score = max(got[1] / aspect, got[2])
        if best is None or score < best[0] - 0.01:
            best = (score, got)
    return best[1]


# --- blocks -----------------------------------------------------------------


def check_blocks(blocks) -> None:
    if blocks is None:
        return
    if not isinstance(blocks, list) or not blocks:
        raise ToolInputError('blocks is a list of {"title": ..., "parts": [references or globs]}.')
    for block in blocks:
        title = block.get("title") if isinstance(block, dict) else None
        if not isinstance(title, str) or not title.strip():
            raise ToolInputError("Every block needs a title.")
        parts = block.get("parts")
        if not isinstance(parts, list) or not parts or not all(isinstance(p, str) for p in parts):
            raise ToolInputError(f"Block {title!r} needs parts: a list of references or globs.")


def assign(blocks: list[dict], references: list[str]) -> tuple[list[str], dict[str, int]]:
    """The blocks' titles, and which one each part is in: the last that names it, or "Other parts"."""
    titles = [b["title"].strip() for b in blocks]
    of: dict[str, int] = {}
    for k, block in enumerate(blocks):
        for pattern in block["parts"]:
            named = [r for r in references if fnmatchcase(r, pattern)]
            if not named:
                raise ToolInputError(f"Block {titles[k]!r}: no part on this sheet matches {pattern!r}.")
            of.update(dict.fromkeys(named, k))
    if rest := [r for r in references if r not in of]:
        if OTHER not in titles:
            titles.append(OTHER)
        of.update(dict.fromkeys(rest, titles.index(OTHER)))
    return titles, of


# A group is what moves together inside a block: given the width there is, it
# returns its size and where each of its stages goes in it.


def _room(stage: Stage) -> tuple[float, float]:
    return stage.box[2] - stage.box[0] + GRID, stage.box[3] - stage.box[1] + GRID


def _column(alike: list[Stage]):
    """Stages with the same transistors and ICs, one under the other with those in line."""
    def lead(stage):
        part = min((i for i in stage.items if len(i.old.pins) > 2),
                   key=lambda i: (i.old.lib_id, natural_key(i.old.reference)))
        return part.at.x - stage.box[0]

    in_line = max(map(lead, alike))
    places, y, width = [], 0.0, 0.0
    for stage in sorted(alike, key=lambda s: min(natural_key(i.old.reference) for i in s.items if len(i.old.pins) > 2)):
        x = _up_to_grid(in_line - lead(stage))
        places.append((stage, x, y))
        w, h = _room(stage)
        width, y = max(width, x + w), _up_to_grid(y + h + CLEAR)
    return lambda limit: (width, y - CLEAR, places)


def _rows(loose: list[Stage]):
    """The two-pin parts that stand alone, in rows: decoupling supply by supply, then the rest."""
    def order(stage):
        item = stage.items[0]
        solo = item.role == "decoupling"
        return not solo, sorted(n for n in item.nets.values() if n) if solo else [], natural_key(item.old.reference)

    loose = sorted(loose, key=order)
    kinds = [[s for s in loose if (s.items[0].role == "decoupling") == solo] for solo in (True, False)]

    def lay(limit):
        for across in range(12, 0, -1):
            rows = [kind[k:k + across] for kind in kinds for k in range(0, len(kind), across)]
            wide = [max(_room(row[k])[0] for row in rows if k < len(row)) for k in range(max(map(len, rows)))]
            width = sum(wide) + CLEAR * (len(wide) - 1)
            if width <= limit or across == 1:
                break
        places, y = [], 0.0
        for row in rows:
            x = 0.0
            for stage, w in zip(row, wide):
                places.append((stage, x, y))
                x = _up_to_grid(x + w + CLEAR)
            y = _up_to_grid(y + max(_room(s)[1] for s in row) + CLEAR)
        return width, y - CLEAR, places

    return lay


def _groups(members: list[Stage]) -> list:
    """What moves together among a block's stages."""
    loose = [s for s in members if len(s.items) == 1 and len(s.items[0].old.pins) <= 2 and s.items[0].role != "hub"]
    alike: dict[tuple, list[Stage]] = defaultdict(list)
    for stage in members:
        active = tuple(sorted(i.old.lib_id for i in stage.items if len(i.old.pins) > 2 and i.role != "hub"))
        if active:
            alike[active].append(stage)
    columns = [group for group in alike.values() if len(group) > 1]
    taken = {id(s) for group in [loose, *columns] for s in group}

    def single(stage):
        return lambda limit: (*_room(stage), [(stage, 0.0, 0.0)])

    out = [single(s) for s in members if id(s) not in taken and s.items[0].role == "hub"]
    out += [_column(group) for group in columns]
    out += [single(s) for s in members if id(s) not in taken and s.items[0].role != "hub"]
    return out + ([_rows(loose)] if loose else [])


def _shapes(members: list[Stage], flags: float, title: str, most_wide: float) -> list[tuple]:
    """The frames that can hold a block: (width, height, places, width of the content),
    each lower than every narrower one. `flags` is the width of the flags it carries."""
    groups = _groups(members)
    fixed = [(flags, FLAG_UP + FLAG_DOWN)] if flags else []
    narrow = [g(0.0)[:2] for g in groups]
    total = sum(w + CLEAR for w, _ in narrow + fixed)
    widest = max(w for w, _ in narrow + fixed)
    found = {}
    for k in range(1, 25):
        limit = max(widest, min(most_wide - 2 * CLEAR, total * k / 12))
        laid = [g(limit) for g in groups]
        corners, w, h = pack([g[:2] for g in laid] + fixed, max(limit, *(g[0] for g in laid), widest), CLEAR)
        outer = (max(_up_to_grid(w + 2 * CLEAR), _up_to_grid(len(title) * TITLE_CHAR + CLEAR)),
                 _up_to_grid(h + TITLE + 2 * CLEAR))
        places = [(stage, x + dx, y + dy) for (_, _, group), (x, y) in zip(laid, corners) for stage, dx, dy in group]
        found.setdefault(outer, ((places, corners[-1] if flags else None), w))
    out: list[tuple] = []
    for (w, h), (places, content) in sorted(found.items()):
        if not out or h < out[-1][1] - 0.01:
            out.append((w, h, places, content))
    return out


@dataclass(frozen=True)
class Tile:
    """Frames of consecutive blocks filling a rectangle: one, two side by side, or one above the other."""
    w: float
    h: float
    cut: str = ""                       # "" one block, "beside", "above"
    parts: tuple = ()                   # the two tiles, or (block, shape)


def _lower_only(tiles: list[Tile], keep: int = 80) -> list[Tile]:
    """The tiles no other is both narrower and lower than, narrowest first."""
    out: list[Tile] = []
    for t in sorted(tiles, key=lambda t: (t.w, t.h)):
        if not out or t.h < out[-1].h - 0.01:
            out.append(t)
    if len(out) > keep:
        out = [out[round(k * (len(out) - 1) / (keep - 1))] for k in range(keep)]
    return out


def tile(shapes: list[list[tuple]], most_wide: float, most_high: float) -> Tile | None:
    """Cut the drawing area into frames, one a block, read left to right and top to bottom in order.

    Every way of cutting a run of blocks in two, side by side or one above the other, is
    tried; the one nearest the area's proportions wins. None if nothing fits.
    """
    n = len(shapes)
    best: dict[tuple[int, int], list[Tile]] = {}
    for length in range(1, n + 1):
        for i in range(n - length + 1):
            j = i + length
            found = [Tile(s[0], s[1], "", (i, s)) for s in shapes[i]] if length == 1 else []
            for k in range(i + 1, j):
                for a in best[i, k]:
                    for b in best[k, j]:
                        if (w := a.w + CLEAR + b.w) <= most_wide + 0.01:
                            found.append(Tile(w, max(a.h, b.h), "beside", (a, b)))
                        if (h := a.h + CLEAR + b.h) <= most_high + 0.01:
                            found.append(Tile(max(a.w, b.w), h, "above", (a, b)))
            best[i, j] = _lower_only([t for t in found if t.w <= most_wide + 0.01 and t.h <= most_high + 0.01])
    return min(best[0, n], key=lambda t: (max(t.w * most_high / most_wide, t.h), t.w * t.h), default=None)


def _spread(t: Tile, box: Box):
    """(block, shape, its frame) of every block of the tile stretched over `box`."""
    x0, y0, x1, y1 = box
    if not t.cut:
        yield (*t.parts, box)
        return
    a, b = t.parts
    if t.cut == "beside":
        edge = _grid(x0 + a.w)
        yield from _spread(a, (x0, y0, edge, y1))
        yield from _spread(b, (_grid(edge + CLEAR), y0, x1, y1))
    else:
        edge = _grid(y0 + a.h)
        yield from _spread(a, (x0, y0, x1, edge))
        yield from _spread(b, (x0, _grid(edge + CLEAR), x1, y1))


def _text_size(node) -> tuple[float, float]:
    """The room a note takes, roughly."""
    font = sexpr.child(sexpr.child(node, "effects") or [], "font")
    size = float((sexpr.values(font, "size") if font else [1.27])[0])
    lines = str(node[1]).split("\n")
    return _up_to_grid(max(len(s) for s in lines) * size * 0.95), _up_to_grid(len(lines) * size * 1.7)


def _set_note(node, x: float, y: float) -> None:
    """Put a note with its lower left corner at (x, y)."""
    moves_mod._set_at(node, (round(x, 4), round(y, 4)))
    effects = sexpr.child(node, "effects")
    if effects is not None:
        side = sexpr.make("justify", sexpr.sym("left"), sexpr.sym("bottom"))
        old = sexpr.child(effects, "justify")
        if old is None:
            effects.append(side)
        else:
            old[:] = side


def _block_frame(title: str, box: Box) -> list[list]:
    x0, y0, x1, y1 = (round(v, 4) for v in box)
    frame = sexpr.make(
        "rectangle", sexpr.make("start", x0, y0), sexpr.make("end", x1, y1),
        sexpr.make("stroke", sexpr.make("width", 0.25), sexpr.make("type", sexpr.sym("dash"))),
        sexpr.make("fill", sexpr.make("type", sexpr.sym("none"))), sexpr.make("uuid", str(uuid.uuid4())))
    font = sexpr.make("font", sexpr.make("size", TITLE_SIZE, TITLE_SIZE), sexpr.make("thickness", 0.5),
                      sexpr.make("bold", sexpr.sym("yes")))
    text = sexpr.make(
        "text", title, sexpr.make("exclude_from_sim", sexpr.sym("no")),
        sexpr.make("at", round(x0 + 2.54, 4), round(y0 + 5.588, 4), 0),
        sexpr.make("effects", font, sexpr.make("justify", sexpr.sym("left"), sexpr.sym("bottom"))),
        sexpr.make("uuid", str(uuid.uuid4())))
    return [frame, text]


def _holds(box: Box, p) -> bool:
    return box[0] <= p[0] <= box[2] and box[1] <= p[1] <= box[3]


def _gap(a: Box, b: Box) -> float:
    return math.hypot(max(a[0] - b[2], b[0] - a[2], 0.0), max(a[1] - b[3], b[1] - a[3], 0.0))


def _stage_of(note, everything: list[Stage]) -> Stage:
    """The stage the note was written by: the one drawn closest to it."""
    x, y = _text_at(note)
    w, h = _text_size(note)
    spot = (x, y - h, x + w, y)

    def near(stage):
        drawn = _join(*(_shift(i.box, i.home[0] - i.at.x, i.home[1] - i.at.y) for i in stage.items))
        return round(_gap(spot, drawn), 1), (drawn[2] - drawn[0]) * (drawn[3] - drawn[1])

    return min(everything, key=near)


def _place_blocks(editor, everything: list[Stage], titles: list[str], found,
                  flags: dict) -> tuple[str | None, tuple[float, float]]:
    """A titled frame for each block, in place of the frames that held parts.

    Returns why not, if they do not fit, and the corner for the flags.
    """
    left, top, right, bottom = editor.drawing_area()
    bottom = min(bottom, editor.title_block()[1])
    homes = [i.home for s in everything for i in s.items]
    old = [(node, box) for node, box in found if any(_holds(box, p) for p in homes)]
    corner = _join(*([box for _, box in old] or [p * 2 for p in homes]))[:2]

    titled, notes, above = [], [], []
    for text in sexpr.children(editor.tree, "text"):
        at = _text_at(text)
        if any(_holds((b[0], b[1], b[2], b[1] + TITLE + GRID), at) for _, b in old):
            titled.append(text)  # the title of a frame that goes
        elif any(_holds(b, at) for _, b in old):  # a remark on the parts it is by: it stays with them
            _stage_of(text, everything).notes.append(text)
        elif not any(_holds(b, at) for _, b in found):
            (above if 0 <= corner[1] - at[1] < 25.4 else notes).append(text)
    for stage in everything:
        x0, y0, x1, y1 = stage.box
        for text in stage.notes:
            w, h = _text_size(text)
            x1, y1 = max(x1, x0 + w), y1 + h
        stage.box = (x0, y0, x1, y1)

    # The PWR_FLAGs go in the block that uses most of the supplies they mark.
    used: dict[int, set] = defaultdict(set)
    for stage in everything:
        for item in stage.items:
            used[stage.frame] |= {_last(n) for n in item.nets.values() if n} | set(item.power.values())
    blocks = sorted(used)
    with_flags = max(blocks, key=lambda k: (len(used[k] & flags.keys()), -k)) if flags else None

    most_wide, most_high = right - left - 2 * GRID, bottom - top - 2 * GRID
    shapes = [_shapes(sorted((s for s in everything if s.frame == k), key=_order),
                      sum(map(_flag_width, flags)) if k == with_flags else 0.0, titles[k], most_wide)
              for k in blocks]

    over = sum(_text_size(t)[1] + 1.27 for t in above)
    under = sum(_text_size(t)[1] + 1.27 for t in notes) + (CLEAR if notes else 0.0)
    best = tile(shapes, most_wide, most_high - over - under)
    if best is None:
        need = sum(min(s[0] * s[1] for s in block) for block in shapes) / most_wide
        return (f"The blocks do not fit the {right - left:.0f} x {bottom - top:.0f} mm sheet (their frames alone "
                f"take {most_wide:.0f} x {need:.0f} mm). Use larger paper."), (0.0, 0.0)
    width, height = best.w, best.h
    x0 = corner[0] if left <= corner[0] and corner[0] + width <= right else (left + right - width) / 2
    y0 = corner[1] if top + over <= corner[1] and corner[1] + height + under <= bottom else top + over
    x0, y0 = _up_to_grid(x0), _up_to_grid(y0)

    drawn, flag_corner = [], (0.0, 0.0)
    for k, (_, _, (places, flags_at), content), box in _spread(best, (x0, y0, _grid(x0 + width), _grid(y0 + height))):
        inset, head = box[0] + max(CLEAR, (box[2] - box[0] - content) / 2), box[1] + CLEAR + TITLE
        for stage, sx, sy in places:
            dx = _up_to_grid(inset + sx - stage.box[0])
            dy = _up_to_grid(head + sy - stage.box[1])
            for item in stage.items:
                _move_item(item, dx, dy)
            under_it = stage.box[3] + dy
            for text in reversed(stage.notes):
                _set_note(text, stage.box[0] + dx, under_it)
                under_it -= _text_size(text)[1]
        if flags_at:
            flag_corner = (_grid(inset + flags_at[0]), _grid(head + flags_at[1]))
        drawn += _block_frame(titles[blocks[k]], box)

    for text in above:
        at = _text_at(text)
        moves_mod._set_at(text, (round(at[0] - corner[0] + x0, 4), round(at[1] - corner[1] + y0, 4)))
    foot = y0 + height + CLEAR
    for text in sorted(notes, key=lambda t: _text_at(t)[::-1]):
        foot += _text_size(text)[1] + 1.27
        _set_note(text, x0, _grid(foot))
    gone = {id(node) for node, _ in old} | {id(text) for text in titled}
    editor.tree[:] = [n for n in editor.tree if id(n) not in gone] + drawn
    editor._move_trailing_blocks_last()
    return None, flag_corner


# --- the tool ---------------------------------------------------------------


def _text_at(node) -> tuple[float, float]:
    at = sexpr.values(node, "at")
    return float(at[0]), float(at[1])


def _items(editor, index, geom, homes) -> list[Item]:
    embedded = _embedded_definitions(editor.tree)
    out = []
    named = {}
    for symbol in sexpr.children(editor.tree, "symbol"):
        if (_reference(symbol) or "").startswith("#PWR") and (on := _placed_unit(index, embedded, symbol)):
            named.update({tidy._key(on.pin_point(p)): _value(symbol) for p in on.pins})
    for symbol in sexpr.children(editor.tree, "symbol"):
        placed = _placed_unit(index, embedded, symbol)
        if (_reference(symbol) or "#").startswith("#") or placed is None or not placed.pins:
            continue
        nets = {p.number: geom.pin_nets.get((placed.reference, p.number)) for p in placed.pins}
        item = Item(symbol, placed, {k: None if (n or "").startswith("unconnected-") else n for k, n in nets.items()},
                    home=homes.get(placed.reference, (placed.x, placed.y)),
                    power={p.number: name for p in placed.pins if (name := named.get(tidy._key(placed.pin_point(p))))})
        _classify(item, geom.power_nets)
        out.append(item)
    return sorted(out, key=lambda i: (natural_key(i.old.reference), i.old.unit))


def _order(stage: Stage) -> tuple:
    """Hubs first, then the stages, and the decoupling supply by supply."""
    lead = stage.items[0]
    solo = lead.role == "decoupling"
    height = 0.0 if solo else -round(stage.box[3] - stage.box[1])  # tall ones together leave less empty sheet
    return (lead.role != "hub", solo, sorted(n for n in lead.nets.values() if n) if solo else [],
            height, natural_key(lead.old.reference))


def _place(editor, everything: list[Stage], found, extra=(0.0, 0.0)) -> tuple[str | None, tuple[float, float]]:
    """Pack the stages into their frames and the frames on the sheet, leaving room for a box of size `extra`.

    Returns why not, if they do not fit, and the corner of that box.
    """
    left, top, right, bottom = editor.drawing_area()
    bottom = min(bottom, editor.title_block()[1])
    aspect = (right - left) / (bottom - top)
    blocks = []
    holders = sorted({s.frame for s in everything},
                     key=lambda f: (f is None, found[f][1][1::-1] if f is not None else ()))
    for f in holders:
        members = sorted((s for s in everything if s.frame == f), key=_order)
        corners, w, h = _best_pack([(s.box[2] - s.box[0] + GRID, s.box[3] - s.box[1] + GRID) for s in members],
                                   CLEAR, right - left - 2 * CLEAR, aspect)
        x, y = (CLEAR, CLEAR + TITLE) if f is not None else (0.0, 0.0)
        blocks.append((f, members, corners, (x, y), (_up_to_grid(w + 2 * x), _up_to_grid(h + x + y))))
    if extra[0]:
        blocks.append((None, [], [], (0.0, 0.0), extra))
    spots, width, height = _best_pack([b[4] for b in blocks], CLEAR, right - left - 2 * GRID, aspect)

    drawn = [found[f][1] for f in holders if f is not None] or \
        [i.home * 2 for s in everything for i in s.items]
    corner = _join(*drawn)[:2]
    texts = [(t, _frame_of(_text_at(t), found)) for t in sexpr.children(editor.tree, "text")]
    # A note just above the frames stays above them.
    notes = [t for t, f in texts if f is None and holders != [None] and 0 <= corner[1] - _text_at(t)[1] < 25.4]
    above = max((corner[1] - _text_at(t)[1] + 2.54 for t in notes), default=0.0)
    if width > right - left - 2 * GRID or height + above > bottom - top - 2 * GRID:
        return (f"The layout needs {width:.0f} x {height + above:.0f} mm and the sheet has "
                f"{right - left:.0f} x {bottom - top:.0f} mm. Use larger paper."), (0.0, 0.0)
    x0 = corner[0] if left <= corner[0] and corner[0] + width <= right else (left + right - width) / 2
    y0 = corner[1] if top + above <= corner[1] and corner[1] + height <= bottom else top + above
    x0, y0 = _up_to_grid(x0), _up_to_grid(y0)

    for (f, members, corners, pad, size), (bx, by) in zip(blocks, spots):
        bx, by = _grid(x0 + bx), _grid(y0 + by)
        for stage, (sx, sy) in zip(members, corners):
            dx, dy = _up_to_grid(bx + pad[0] + sx - stage.box[0]), _up_to_grid(by + pad[1] + sy - stage.box[1])
            for item in stage.items:
                _move_item(item, dx, dy)
        if f is None:
            continue
        node, was = found[f]
        _reframe(node, (bx, by, bx + size[0], by + size[1]))
        for text, inside in texts:
            if inside == f:
                x, y = _text_at(text)
                moves_mod._set_at(text, (round(x - was[0] + bx, 4), round(y - was[1] + by, 4)))
    for text in notes:
        x, y = _text_at(text)
        moves_mod._set_at(text, (round(x - corner[0] + x0, 4), round(y - corner[1] + y0, 4)))
    return None, (_grid(x0 + spots[-1][0]), _grid(y0 + spots[-1][1]))


def _level_power_symbols(editor, index, items: list[Item]) -> None:
    """A supply symbol on an upright part points up and a ground symbol down, however the part was drawn."""
    ways = {tidy._key(i.at.pin_point(p)): i.at.pin_outward(p) for i in items
            if i.role in ("up", "down", "decoupling") for p in i.at.pins if round(i.at.pin_outward(p)[0]) == 0}
    embedded = _embedded_definitions(editor.tree)
    for symbol in sexpr.children(editor.tree, "symbol"):
        if not (_reference(symbol) or "").startswith("#PWR"):
            continue
        old = _placed_unit(index, embedded, symbol)
        if old is None or not old.pins or tidy._key(old.pin_point(old.pins[0])) not in ways:
            continue
        # Turned by where its pin says the drawing lies: not every ground is drawn pointing down at angle 0.
        dx, dy = ways[tidy._key(old.pin_point(old.pins[0]))]
        new = replace(old, angle=(math.degrees(math.atan2(-dy, dx)) - old.pins[0].angle) % 360)
        moves_mod._set_at(symbol, (new.x, new.y), int(round(new.angle)) % 360)
        body = _bounds([new.to_canvas(x, y) for x, y in _local_points(embedded[new.lib_id], 1, False)])
        for prop in sexpr.children(symbol, "property"):
            if prop[1] == "Value":  # just past the tip
                y = body[1] - 1.27 if new.y - body[1] > body[3] - new.y else body[3] + 1.27
                # A field turns with its symbol: 90 on a symbol lying on its side reads level.
                moves_mod._set_at(prop, (new.x, round(y, 4)), 90 if round(new.angle) % 180 == 90 else 0)
                effects = sexpr.child(prop, "effects")  # and centred under or over the tip
                if effects is not None:
                    effects[:] = [n for n in effects
                                  if not (isinstance(n, list) and n and n[0] == sexpr.sym("justify"))]


def _share_power_symbols(editor, index, items: list[Item]) -> None:
    """Neighbouring pins of a part on one supply get one symbol and a wire, not names on top of each other."""
    embedded = _embedded_definitions(editor.tree)
    symbols = {}
    for symbol in sexpr.children(editor.tree, "symbol"):
        if (_reference(symbol) or "").startswith("#PWR") and (on := _placed_unit(index, embedded, symbol)) and on.pins:
            symbols[tidy._key(on.pin_point(on.pins[0]))] = symbol
    builder = editor._builder()
    gone: set[int] = set()
    for item in items:
        if len(item.old.pins) <= 2:
            continue
        rows: dict[tuple, dict] = defaultdict(dict)
        for pin in item.at.pins:
            if name := item.power.get(pin.number):
                x, y = item.at.pin_point(pin)
                dx, dy = (round(v) for v in item.at.pin_outward(pin))
                rows[name, dx, dy, round(x if dx else y, 2)][round(y if dx else x, 2)] = (x, y)
        for row in rows.values():
            runs: list[list] = []
            last = None
            for across in sorted(row):
                if last is None or across - last > 2.55:
                    runs.append([])
                runs[-1].append(row[across])
                last = across
            for run in runs:
                for a, b in zip(run, run[1:]):
                    builder.add_wire(a, b)
                for p in run[1:-1]:
                    builder.add_junction(p)
                keep = len(run) // 2  # in the middle, farthest from another supply's name beside the run
                gone |= {id(symbols[tidy._key(p)]) for k, p in enumerate(run) if k != keep and tidy._key(p) in symbols}
    editor.tree[:] = [n for n in editor.tree if id(n) not in gone]
    editor._merge(builder)


def _wire(editor, index, everything: list[Stage]) -> tuple[int, list[str]]:
    """Draw each stage's own nets; a net that goes on elsewhere keeps its name on the wire."""
    jobs = []
    for stage in everything:
        pins: dict[str, dict] = defaultdict(dict)
        for item in stage.items:
            for pin in item.at.pins:
                net = item.nets.get(pin.number)
                if net in stage.inside and net.startswith("/"):
                    dx, dy = item.at.pin_outward(pin)
                    p = item.at.pin_point(pin)
                    pins[net][wiring._key(p)] = (p, (round(dx), round(dy)))
        jobs += [(net, on) for net, on in pins.items() if len(on) > 1]
    result: dict[str, list] = {"routed": [], "unrouted": [], "skipped": []}
    kept = []
    for net, on in sorted(jobs, key=lambda j: (len(j[1]), natural_key(j[0]))):
        text = net[1:]
        labels = [n for n in sexpr.children(editor.tree, "label")
                  if str(n[1]) == text and wiring._key(wiring._at(n)) in on]
        done = len(result["routed"])
        # Not a net named by a global or hierarchical label, or with a pin off the grid.
        if {wiring._key(wiring._at(n)) for n in labels} == set(on) and all(wiring._cell(p) for p, _ in on.values()):
            wiring.route_labelled(editor, index, wiring._Net(text, pins=on, labels=labels), None, 5, result)
        if len(result["routed"]) == done:
            kept.append(text)
    return len(result["routed"]), kept


def layout_and_verify(install, index, path, dry_run: bool = False, swap=None, blocks=None) -> dict:
    """Lay the sheet out and prove it. `swap(editor, geom)` may first change parts whose
    wiring is by then names on their pins; it returns where the parts it moved were.
    `blocks`, a list of {"title", "parts"}, says which titled frame each part goes in."""
    check_blocks(blocks)
    out = _layout(install, index, path, dry_run, swap, True, blocks)
    if out.get("power_symbols") and out.get("verification", "").startswith("failed"):
        # A supply symbol joins every sheet; where that would change the project, the names stay labels.
        why = out.get("changed_nets")
        out = _layout(install, index, path, dry_run, swap, False, blocks)
        out["supplies_left_as_names"] = {"because": "a power symbol would join nets of other sheets or add an ERC "
                                                    "violation", "changed_nets": why}
    return out


def _layout(install, index, path, dry_run: bool, swap, supplies_drawn: bool, blocks) -> dict:
    path = Path(path)
    editor = SchematicEditor.load(path)
    original = path.read_text(encoding="utf-8")
    project = wiring.begin_checks(install, path, original)
    net_before = wiring._netlist_of_text(install, original)
    geom_before = tidy.SheetGeometry.load(editor, index, net_before)
    audit_before = tidy.audit(geom_before)["totals"]
    netlist, temporary, flags = detach(editor, index, geom_before, net_before)
    geom = tidy.SheetGeometry.load(editor, index, netlist)
    supplies = draw_supplies(editor, index, geom, netlist) if supplies_drawn else {}
    geom = tidy.SheetGeometry.load(editor, index, netlist)
    homes = {}
    if swap:
        homes = swap(editor, geom)
        geom = tidy.SheetGeometry.load(editor, index, netlist)
    embedded = _embedded_definitions(editor.tree)
    items = _items(editor, index, geom, homes)
    if not items:
        return {"moves": [], "written": False, "message": "No movable symbols on this sheet."}

    flags = {supplies[n][1] if n in supplies else n: supplies[n][0] if n in supplies else lib_id
             for n, lib_id in flags.items()}
    flags = {**_undriven(items, supplies, geom), **flags}
    found = frames(editor.tree)
    if blocks is None:
        everything = stages(items, geom.power_nets, lambda i: _frame_of(i.home, found))
    else:
        titles, of = assign(blocks, [i.old.reference for i in items])
        everything = stages(items, geom.power_nets, lambda i: of[i.old.reference])
    for stage in everything:
        arrange(embedded, stage, geom.power_nets)
    if blocks is None:
        problem, corner = _place(editor, everything, found,
                                 (sum(map(_flag_width, flags)), FLAG_UP + FLAG_DOWN) if flags else (0.0, 0.0))
    else:
        problem, corner = _place_blocks(editor, everything, titles, found, flags)
    if problem:
        return {"moves": [], "written": False, "message": problem}

    # Everything at once, the names and power symbols with their pins.
    specs = [Move(i.old.reference, i.old.unit, (i.at.x, i.at.y), None, i.at.angle % 360, None) for i in items
             if (i.at.x, i.at.y, i.at.angle % 360) != (i.old.x, i.old.y, i.old.angle % 360)]
    if specs:
        plan = moves_mod.plan_moves(editor, index, geom, specs)
        moves_mod.apply_moves(editor, index, geom, plan, specs)
    for item in items:
        if len(item.old.pins) == 2 and item.role != "hub":
            _write_fields(item, _body(embedded, item, item.at))
    _level_power_symbols(editor, index, items)
    _share_power_symbols(editor, index, items)
    _draw_flags(editor, index, flags, corner)

    routed, kept = _wire(editor, index, everything)
    label = sexpr.sym("label")
    editor.tree[:] = [n for n in editor.tree
                      if not (isinstance(n, list) and n and n[0] == label and str(n[1]) in temporary)]
    after = tidy.SheetGeometry.load(editor, index, net_before)
    out = {"moves": [{"reference": i.old.reference, "unit": i.old.unit, "to": [i.at.x, i.at.y],
                      "angle": i.at.angle % 360} for i in items],
           "stages": [[i.old.reference for i in s.items] for s in everything if len(s.items) > 1],
           "upright": {role: [i.old.reference for i in items if i.role == role]
                       for role in ("up", "down", "decoupling")},
           "power_symbols": {text: name for text, (_, name) in supplies.items()}, "flagged": sorted(flags),
           "wired_nets": routed, "left_as_names": kept,
           "audit_before": audit_before, "audit_after": tidy.audit(after)["totals"]}
    if blocks is not None:
        out["blocks"] = {title: sorted({i.old.reference for i in items if of[i.old.reference] == k}, key=natural_key)
                         for k, title in enumerate(titles) if k in of.values()}
    return wiring.verify_and_write(install, path, editor, original, out, dry_run, project,
                                   same_pin_names=swap is None,
                                   renamed={text: name for text, (_, name) in supplies.items()})
