"""Move parts on a drawn sheet, keeping every connection.

Planning decides what travels with the moved parts and what is cut:

- *Carried*: wiring and its decorations (labels, power symbols, junctions,
  no-connects) that reach only pins of moved parts. They move rigidly.
- *Broken*: a run from a moved pin to wiring that stays. It is walked from
  the pin, round plain corners, to the first point where something else
  connects (a branch, a junction, another part's pin); that walk is removed
  and the point where it met the rest is kept to rejoin the moved pin to.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace

from pathlib import Path

from . import sexpr, tidy, tidy_view, wiring
from .editor import SchematicEditor, _bounds, _text_box, _embedded_definitions, _intersects, _local_points, _placed_unit, _reference
from .errors import ToolInputError
from .generator import GRID, PlacedSymbol
from .router import route_islands, route_tree, segments
from .tidy import Point, SheetGeometry, Wire, _key

ANGLES = (0, 90, 180, 270)


@dataclass
class Move:
    reference: str
    unit: int | None = None
    to: Point | None = None
    by: Point | None = None
    angle: float | None = None
    mirror: str | None = None

    @classmethod
    def from_dict(cls, d: dict) -> "Move":
        ref = d.get("reference")
        if not ref:
            raise ToolInputError("A move needs a reference.", remedy='Give {"reference": "R1", "by": [dx, dy]}.')
        to, by = d.get("to"), d.get("by")
        if (to is None) == (by is None):
            raise ToolInputError(f"Move of {ref}: give exactly one of 'to' and 'by'.",
                                 remedy="'to' is the new symbol origin, 'by' an offset, both [x, y] in mm.")
        mirror = d.get("mirror")
        if mirror not in (None, "x", "y", "none"):
            raise ToolInputError(f"Move of {ref}: mirror must be 'x', 'y', 'none' (not mirrored) or null (as it is).")
        angle = d.get("angle")
        if angle is not None and int(angle) % 360 not in ANGLES:
            raise ToolInputError(f"Move of {ref}: angle must be 0, 90, 180 or 270.")
        unit = d.get("unit")
        return cls(ref, int(unit) if unit is not None else None,
                   tuple(map(float, to)) if to is not None else None,
                   tuple(map(float, by)) if by is not None else None,
                   float(angle) % 360 if angle is not None else None, mirror)


@dataclass
class Cut:
    net: str | None
    pin: tuple[str, str]
    removed: list = field(default_factory=list)
    island_point: Point | None = None


@dataclass
class Plan:
    symbols: list = field(default_factory=list)
    carried: list = field(default_factory=list)
    broken: list[Cut] = field(default_factory=list)
    #: (reference, pin number) of every moved pin -> its point before the move
    moved_pins: dict = field(default_factory=dict)
    #: pins of moved parts that end where they were: their wiring is left alone
    fixed: set = field(default_factory=set)
    #: the same pins -> their point and outward direction after apply_moves
    new_pins: dict = field(default_factory=dict)
    new_exits: dict = field(default_factory=dict)


def _new_placement(old: PlacedSymbol, moves: list[Move]) -> PlacedSymbol:
    move = next(m for m in moves if m.reference == old.reference and (m.unit is None or m.unit == old.unit))
    x, y = (move.to if move.to is not None else (old.x + move.by[0], old.y + move.by[1]))
    return replace(old, x=_snap(x), y=_snap(y),
                   angle=move.angle if move.angle is not None else old.angle,
                   mirror=old.mirror if move.mirror is None else None if move.mirror == "none" else move.mirror)


def _unit_of(symbol) -> int:
    return int(sexpr.value(symbol, "unit", 1) or 1)


def _unit_count(tree, reference: str) -> int:
    return sum(1 for s in sexpr.children(tree, "symbol") if _reference(s) == reference)


def plan_moves(editor, index, geom: SheetGeometry, moves: list[Move]) -> Plan:
    plan = Plan()
    tree = editor.tree
    embedded = _embedded_definitions(tree)
    for move in moves:
        found = [s for s in sexpr.children(tree, "symbol")
                 if _reference(s) == move.reference and (move.unit is None or _unit_of(s) == move.unit)]
        if not found:
            what = move.reference + (f" unit {move.unit}" if move.unit is not None else "")
            raise ToolInputError(f"No {what} on this sheet.", remedy="Check the reference with list_schematic_symbols.")
        plan.symbols += [s for s in found if all(s is not t for t in plan.symbols)]
    for symbol in plan.symbols:
        placed = _placed_unit(index, embedded, symbol)
        if placed is None:
            continue
        new = _new_placement(placed, moves)
        if (new.x, new.y, new.angle % 360, new.mirror) == (placed.x, placed.y, placed.angle % 360, placed.mirror):
            what = placed.reference + (f" unit {placed.unit}" if _unit_count(tree, placed.reference) > 1 else "")
            raise ToolInputError(
                f"Nothing moves: {what} is already at ({placed.x:g}, {placed.y:g}), angle {placed.angle:g}.",
                remedy="Give another 'to', 'by', angle or mirror; list_schematic_symbols shows where each unit is.")
        for pin in placed.pins:
            key = (placed.reference, pin.number)
            if _key(new.pin_point(pin)) == _key(placed.pin_point(pin)):
                plan.fixed.add(key)  # it ends where it was: like wiring that stays
            else:
                plan.moved_pins[key] = _key(placed.pin_point(pin))
    moved_points = set(plan.moved_pins.values())
    moved_ids = {id(s) for s in plan.symbols}

    # What hangs on the sheet at each point, besides wires.
    decor: dict[Point, list] = {}
    for symbol in sexpr.children(tree, "symbol"):
        ref = _reference(symbol) or ""
        if not ref.startswith("#"):
            continue
        placed = _placed_unit(index, embedded, symbol)
        for pin in placed.pins if placed else []:
            decor.setdefault(_key(placed.pin_point(pin)), []).append(symbol)
    for kind in ("label", "global_label", "hierarchical_label", "no_connect"):
        for node in sexpr.children(tree, kind):
            decor.setdefault(_key(sexpr.values(node, "at")), []).append(node)
    junction_at = {_key(sexpr.values(j, "at")): j for j in sexpr.children(tree, "junction")}
    stay_pins = {p for key, (p, _) in geom.pins.items() if key not in plan.moved_pins}

    carried: list = []
    taken: set[int] = set()

    def carry(node) -> None:
        if id(node) not in taken and id(node) not in moved_ids:
            taken.add(id(node))
            carried.append(node)

    # Whole pieces that reach only moved pins travel with them.
    pieces: dict[int, list[Wire]] = {}
    for w in geom.wires:
        pieces.setdefault(w.piece, []).append(w)
    for wires in pieces.values():
        on = lambda p: any(w.touches(p) for w in wires)  # noqa: E731
        if not any(on(p) for p in moved_points) or any(on(p) for p in stay_pins):
            continue
        for w in wires:
            carry(w.node)
        for p, nodes in decor.items():
            if on(p):
                for n in nodes:
                    carry(n)
        for p, j in junction_at.items():
            if on(p):
                carry(j)

    # Runs from a moved pin into wiring that stays.
    for key, start in plan.moved_pins.items():
        if any(w.touches(start) and id(w.node) in taken for w in geom.wires):
            continue  # its piece is carried
        on_start = [w for w in geom.wires if w.touches(start)]
        if not on_start:
            for n in decor.get(start, []):
                carry(n)  # a label or power symbol right on the pin
            continue
        cut = _walk(geom, key, start, on_start, moved_points, stay_pins, decor, junction_at, carry)
        if cut is None:  # the run ended in decorations or another moved pin: it travels
            continue
        if cut.removed:
            for n in decor.get(start, []):
                carry(n)
        plan.broken.append(cut)
    plan.carried = carried
    return plan


def _walk(geom, key, start, on_start, moved_points, stay_pins, decor, junction_at, carry):
    """Follow the run from a moved pin; return its Cut, or None if it is carried."""
    net = geom.net_at(start)
    if len(on_start) != 1 or start != on_start[0].a and start != on_start[0].b or start in junction_at:
        return Cut(net, key, [], start)  # the pin sits among other wiring: nothing to take away
    walked: list[Wire] = []
    point, wire = start, on_start[0]
    attached = set(decor) | set(stay_pins) | set(junction_at) | {e for w in geom.wires for e in (w.a, w.b)}
    while True:
        if any(wire.interior(p) for p in attached):  # a label, T or pin midway: the wire belongs to the rest
            return Cut(net, key, [w.node for w in walked], point)
        walked.append(wire)
        point = wire.b if wire.a == point else wire.a
        others = [w for w in geom.wires if w.touches(point) and all(w is not v for v in walked)]
        ends_here = [w for w in others if point in (w.a, w.b)]
        if point in moved_points:  # a run between two moved pins
            for w in walked:
                carry(w.node)
            return None
        branch = (point in stay_pins or point in junction_at or len(others) != len(ends_here)
                  or len(ends_here) > 1)
        if branch:
            return Cut(net, key, [w.node for w in walked], point)
        if not ends_here:  # a loose end, at most a label or power symbol on it
            for n in [w.node for w in walked] + decor.get(point, []):
                carry(n)
            return None
        if decor.get(point):  # a corner carrying a label: the label belongs to the rest
            return Cut(net, key, [w.node for w in walked], point)
        wire = ends_here[0]


# --- applying ----------------------------------------------------------------


def _snap(v: float) -> float:
    return round(round(v / GRID) * GRID, 4)


def _frame(placed: PlacedSymbol):
    """(origin, 2x2 matrix) taking library coordinates to the canvas."""
    o = placed.to_canvas(0.0, 0.0)
    ex, ey = placed.to_canvas(1.0, 0.0), placed.to_canvas(0.0, 1.0)
    return o, ((ex[0] - o[0], ey[0] - o[0]), (ex[1] - o[1], ey[1] - o[1]))


def _transform(old: PlacedSymbol, new: PlacedSymbol):
    """Canvas point under `old` -> the same point of the part under `new`."""
    o, a = _frame(old)
    n, b = _frame(new)
    det = a[0][0] * a[1][1] - a[0][1] * a[1][0]
    inv = ((a[1][1] / det, -a[0][1] / det), (-a[1][0] / det, a[0][0] / det))

    def f(p):
        dx, dy = p[0] - o[0], p[1] - o[1]
        lx, ly = inv[0][0] * dx + inv[0][1] * dy, inv[1][0] * dx + inv[1][1] * dy
        return (round(n[0] + b[0][0] * lx + b[0][1] * ly, 4), round(n[1] + b[1][0] * lx + b[1][1] * ly, 4))

    return f


def _set_at(node, p, angle=None) -> None:
    at = sexpr.child(node, "at")
    at[1], at[2] = p[0], p[1]
    if angle is not None:
        if len(at) > 3:
            at[3] = angle
        else:
            at.append(angle)


def _move_fields(symbol, f, turn: float) -> None:
    for prop in sexpr.children(symbol, "property"):
        at = sexpr.child(prop, "at")
        if at is None:
            continue
        p = f((float(at[1]), float(at[2])))
        old = float(at[3]) if len(at) > 3 else 0.0
        _set_at(prop, p, 90 if round(old + turn) % 180 == 90 else 0)


def _turn_label(node, f, p) -> None:
    """Carry a label with its part, so its text still runs the same way from the pin.

    KiCad keeps text upright: 180 is drawn like 0 and 270 like 90, and the
    justification says to which side of the anchor it runs, so both change.
    """
    at = sexpr.values(node, "at")
    upright = round(float(at[2]) if len(at) > 2 else 0.0) % 180 == 90
    effects = sexpr.child(node, "effects")
    justify = sexpr.child(effects, "justify") if effects is not None else None
    side = -1 if justify is not None and "right" in map(str, justify[1:]) else 1
    q = f(p)
    end = f((p[0], p[1] - side) if upright else (p[0] + side, p[1]))
    angle, (across, _) = LABEL_SIDE[(round(end[0] - q[0]), round(end[1] - q[1]))]
    _set_at(node, q, angle)
    if effects is None:
        return
    if justify is None:
        justify = sexpr.make("justify")
        effects.append(justify)
    justify[1:] = [sexpr.Sym(across), *(j for j in justify[1:] if str(j) not in ("left", "right"))]


def _body_box(index, embedded, symbol):
    placed = _placed_unit(index, embedded, symbol)
    definition = embedded.get(str(sexpr.value(symbol, "lib_id", "")))
    if placed is None or definition is None:
        return None
    pts = [placed.to_canvas(x, y) for x, y in _local_points(definition, placed.unit, include_pins=False)]
    return _bounds(pts) if pts else None


def apply_moves(editor, index, geom: SheetGeometry, plan: Plan, moves: list[Move]) -> dict:
    """Move the planned parts and what they carry; take the broken runs away.

    Checked first, changing nothing on failure: no moved pin may land on
    wiring, a pin or a label of another net, and no moved body may overlap
    another part's.
    """
    tree = editor.tree
    embedded = _embedded_definitions(tree)
    placements = []  # (symbol, old PlacedSymbol, new PlacedSymbol, transform)
    for symbol in plan.symbols:
        old = _placed_unit(index, embedded, symbol)
        new = _new_placement(old, moves)
        placements.append((symbol, old, new, _transform(old, new)))

    # Where the moved pins land.
    removed = {id(n) for cut in plan.broken for n in cut.removed}
    carried = {id(n) for n in plan.carried}
    staying = [w for w in geom.wires if id(w.node) not in removed and id(w.node) not in carried]
    stay_pins = {p: key for key, (p, _) in geom.pins.items() if key not in plan.moved_pins}
    stay_labels = [lab for lab in geom.labels if id(lab.node) not in carried]
    new_pins = {}
    for symbol, old, new, _ in placements:
        for pin in new.pins:
            key = (new.reference, pin.number)
            if key in plan.fixed:
                continue
            q = _key(new.pin_point(pin))
            new_pins[key] = q
            dx, dy = new.pin_outward(pin)
            plan.new_exits[key] = (round(dx), round(dy))
            net = geom.pin_nets.get(key)
            hit = next((w for w in staying if w.touches(q) and (w.net is None or w.net != net)), None)
            what = (f"a wire of {hit.net or 'an unnamed net'}" if hit else
                    f"pin {stay_pins[q][0]}:{stay_pins[q][1]}" if q in stay_pins else
                    next((f"label {lab.text}" for lab in stay_labels
                          if lab.at == q and geom.net_at(q) != net), None))
            if what:
                raise ToolInputError(
                    f"{key[0]} pin {key[1]} lands on {what} at ({q[0]:g}, {q[1]:g}).",
                    remedy="Move it a grid step or two further, or clear that spot first.")

    moving = {id(s) for s in plan.symbols}
    others = [b for s in sexpr.children(tree, "symbol")
              if id(s) not in moving and id(s) not in carried and not (_reference(s) or "").startswith("#")
              for b in [_body_box(index, embedded, s)] if b]
    for symbol, old, new, f in placements:
        box = _body_box(index, embedded, symbol)
        if box is None:
            continue
        a, b = f((box[0], box[1])), f((box[2], box[3]))
        moved_box = (min(a[0], b[0]) + 0.1, min(a[1], b[1]) + 0.1, max(a[0], b[0]) - 0.1, max(a[1], b[1]) - 0.1)
        if any(_intersects(moved_box, o) for o in others):
            raise ToolInputError(f"{new.reference} at ({new.x:g}, {new.y:g}) overlaps another part.",
                                 remedy="Choose a free spot; schematic_audit's picture shows the area.")

    # Nothing refused: change the tree.
    old_pins = plan.moved_pins
    owner = {}  # moved pin key -> transform
    for symbol, old, new, f in placements:
        for pin in old.pins:
            owner[(old.reference, pin.number)] = (f, new.angle - old.angle)

    def nearest(p):
        key = min(old_pins, key=lambda k: abs(old_pins[k][0] - p[0]) + abs(old_pins[k][1] - p[1]))
        return owner[key]

    for symbol, old, new, f in placements:
        _move_fields(symbol, f, new.angle - old.angle)
        _set_at(symbol, (new.x, new.y), new.angle)
        mirror = sexpr.child(symbol, "mirror")
        if new.mirror and mirror is None:
            symbol.insert(symbol.index(sexpr.child(symbol, "at")) + 1, sexpr.make("mirror", sexpr.Sym(new.mirror)))
        elif new.mirror and mirror is not None:
            mirror[1] = sexpr.Sym(new.mirror)
        elif mirror is not None:
            symbol.remove(mirror)
    for node in plan.carried:
        kind = str(node[0])
        if kind == "wire":
            ends = [(float(xy[1]), float(xy[2])) for xy in sexpr.children(sexpr.child(node, "pts"), "xy")]
            f, _ = nearest(((ends[0][0] + ends[-1][0]) / 2, (ends[0][1] + ends[-1][1]) / 2))
            for xy, p in zip(sexpr.children(sexpr.child(node, "pts"), "xy"), ends):
                xy[1], xy[2] = f(p)
            continue
        at = sexpr.values(node, "at")
        p = (float(at[0]), float(at[1]))
        f, turn = nearest(p)
        if kind in ("junction", "no_connect"):
            _set_at(node, f(p))
        elif kind != "symbol":  # labels
            _turn_label(node, f, p)
        else:  # power symbols turn with the part
            angle = (float(at[2]) if len(at) > 2 else 0.0) + turn
            _set_at(node, f(p), round(angle) % 360)
            _move_fields(node, f, turn)
    editor.tree[:] = [n for n in editor.tree if id(n) not in removed]
    plan.new_pins = new_pins
    return {"moved": [{"reference": new.reference, "unit": new.unit, "at": [new.x, new.y], "angle": new.angle}
                      for _, _, new, _ in placements],
            "carried": len(plan.carried), "removed_wires": len(removed)}


# --- reconnecting -------------------------------------------------------------

LABEL_SIDE = {(1, 0): (0, ["left", "bottom"]), (-1, 0): (180, ["right", "bottom"]),
              (0, -1): (90, ["left", "bottom"]), (0, 1): (270, ["right", "bottom"])}


def _power_symbol_for(editor, index, geom: SheetGeometry, net: str):
    """(lib_id, value) of a power symbol already on `net`, or None."""
    embedded = _embedded_definitions(editor.tree)
    for symbol in sexpr.children(editor.tree, "symbol"):
        if not (_reference(symbol) or "").startswith("#PWR"):
            continue
        placed = _placed_unit(index, embedded, symbol)
        if placed and any(geom.net_at(_key(placed.pin_point(p))) == net for p in placed.pins):
            value = next((str(p[2]) for p in sexpr.children(symbol, "property") if p[1] == "Value"), None)
            return str(sexpr.value(symbol, "lib_id")), value
    return None


def _drop_stale_junction(editor, geom: SheetGeometry, point: Point) -> None:
    """A junction left with fewer than three arms after a run was cut away."""
    arms = sum(1 for w in geom.wires if point in (w.a, w.b)) + 2 * sum(1 for w in geom.wires if w.interior(point))
    arms += sum(1 for p, _ in geom.pins.values() if p == point)
    if arms < 3:
        editor.tree[:] = [n for n in editor.tree
                          if not (isinstance(n, list) and n and n[0] == sexpr.Sym("junction") and _key(sexpr.values(n, "at")) == point)]


def _prune_dangling(editor, index, net_before: dict, point: Point) -> None:
    """Take back a run left hanging at `point`, up to where something else connects, even midway along a wire."""
    while point is not None:
        geom = tidy.SheetGeometry.load(editor, index, net_before)
        at = [w for w in geom.wires if w.touches(point)]
        joints = {p for p, _ in geom.pins.values()} | geom.power_points | set(geom.flag_pins) | geom.junctions
        joints |= {lab.at for lab in geom.labels}
        if point in joints or len(at) != 1 or point not in (at[0].a, at[0].b):
            return
        wire = at[0]
        joints |= {e for w in geom.wires if w is not wire for e in (w.a, w.b)}
        midway = [p for p in joints if wire.interior(p)]
        if midway:
            stop = min(midway, key=lambda p: abs(p[0] - point[0]) + abs(p[1] - point[1]))
            for xy in sexpr.children(sexpr.child(wire.node, "pts"), "xy"):
                if _key(xy[1:3]) == point:
                    xy[1], xy[2] = stop
            _drop_stale_junction(editor, tidy.SheetGeometry.load(editor, index, net_before), stop)
            return
        editor.tree[:] = [n for n in editor.tree if n is not wire.node]
        point = wire.b if wire.a == point else wire.a


def _reconnect(editor, index, plan: Plan, net_before: dict, geom_before: SheetGeometry, out: dict) -> None:
    for cut in plan.broken:
        q, d = plan.new_pins[cut.pin], plan.new_exits[cut.pin]
        net = cut.net or geom_before.pin_nets.get(cut.pin)
        if net is None:
            continue
        if net in geom_before.power_nets:
            found = _power_symbol_for(editor, index, geom_before, net)
            spot = _power_spot(editor, index, net_before, found, q, d) if found else None
            if spot:  # else no clear spot: wire it back to where it was cut instead
                at, e = spot
                builder = editor._builder()
                if at != q:
                    builder.add_wire(q, at)
                    out["added_wires"] += 1
                builder.add_power_symbol(index, found[0], at, e, value=found[1], level_value=True)
                editor._merge(builder)
                out["power_symbols_added"] += 1
                _prune_dangling(editor, index, net_before, cut.island_point)
                continue
        geom = tidy.SheetGeometry.load(editor, index, net_before)
        _drop_stale_junction(editor, geom, cut.island_point)
        geom = tidy.SheetGeometry.load(editor, index, net_before)
        edges, arms, obj = _join(editor, index, geom, cut, q, d)
        if edges is None:
            _fallback_label(editor, index, net_before, geom_before, net, q, d, cut, out)
            _prune_dangling(editor, index, net_before, cut.island_point)
            continue
        runs, _ = segments(edges) if edges else ([], [])
        degree = dict(arms)
        for e in edges:
            for c in e:
                degree[c] = degree.get(c, 0) + 1
        existing = {wiring._cell(_key(sexpr.values(j, "at"))) for j in sexpr.children(editor.tree, "junction")}
        joints = sorted(c for c in {c for e in edges for c in e} if degree[c] >= 3 and c not in existing)
        wiring._apply(editor, obj, runs, joints, None)
        out["added_wires"] += len(runs)
        _prune_dangling(editor, index, net_before, cut.island_point)


def _join(editor, index, geom: SheetGeometry, cut: Cut, q: Point, d):
    """New wiring from the moved pin back to the piece it was cut from."""
    pieces = {w.piece for w in geom.wires if w.touches(cut.island_point)}
    island = [w for w in geom.wires if w.piece in pieces]
    name = (cut.net or "").lstrip("/")
    if island:
        pins = {p: (p, e) for p, e in geom.pins.values() if any(w.touches(p) for w in island)}
        pins[q] = (q, d)
        obj = wiring._Net(name, pins=pins, wires=[w.node for w in island],
                          islands=[{"wires": [w.node for w in island], "pins": set(pins) - {q}}])
        grid = wiring._grid(editor, index, obj)
        goals, avoid, arms = wiring._island_cells(editor, obj, grid)
        if not all(goals):
            return None, {}, obj
        start, cut_cell = wiring._cell(q), wiring._cell(cut.island_point)
        edges = None
        if any(cut_cell in g for g in goals):  # back where it was cut, so no stub is left dangling
            edges = route_islands(grid, [{cut_cell}], [start], {start: d}, avoid)
        if edges is None:
            edges = route_islands(grid, goals, [start], {start: d}, avoid)
        return edges, arms, obj
    other = next(((p, e) for p, e in geom.pins.values() if p == cut.island_point), None)
    if other is None:
        return None, {}, None
    obj = wiring._Net(name, pins={q: (q, d), other[0]: other})
    grid = wiring._grid(editor, index, obj)
    cells = {wiring._cell(q): d, wiring._cell(other[0]): other[1]}
    return route_tree(grid, list(cells), cells), {}, obj


LABEL_STEPS = 4  # how far out, in 2.54 mm steps, a fallback label may go to read clear


def _font_size(node, default: float = 1.27) -> float:
    font = sexpr.child(sexpr.child(node, "effects") or [], "font") or []
    size = sexpr.values(font, "size") if font else None
    return float(size[0]) if size else default


def _shown(prop) -> bool:
    """A field drawn on the sheet: not empty and not hidden (either file format)."""
    effects = sexpr.child(prop, "effects") or []
    for hide in (sexpr.child(prop, "hide"), sexpr.child(effects, "hide")):
        if hide is not None and (len(hide) < 2 or sexpr.as_text(hide[1]) != "no"):
            return False
    return len(prop) > 2 and str(prop[2]) != "" and sexpr.Sym("hide") not in effects


def _centred_box(x: float, y: float, vertical: bool, text: str, size: float = 1.27):
    half = (len(text) * size) / 2 + size / 2
    return ((x - size, y - half, x + size, y + half) if vertical else (x - half, y - size, x + half, y + size))


def _power_extent(index, placed, symbol, value_prop) -> list:
    """Boxes a power symbol takes: its body and, if shown, its value text."""
    definition = index.definition(placed.lib_id)
    boxes = []
    pts = [placed.to_canvas(x, y) for x, y in _local_points(definition, placed.unit, include_pins=False)]
    if pts:
        boxes.append(_bounds(pts))
    if value_prop is not None and _shown(value_prop):
        at = sexpr.values(value_prop, "at")
        reads = (float(at[2]) if len(at) > 2 else 0.0) + placed.angle
        boxes.append(_centred_box(float(at[0]), float(at[1]), round(reads) % 180 == 90, str(value_prop[2]),
                                  _font_size(value_prop)))
    return boxes


def _occupied(editor, index) -> list:
    """Boxes of everything drawn that a new symbol or label should keep off:
    label and note text, part bodies, power symbols and every shown field."""
    embedded = _embedded_definitions(editor.tree)
    boxes = [_text_box(float(at[0]), float(at[1]), float(at[2]) if len(at) > 2 else 0.0, str(n[1]), _font_size(n))
             for kind in ("label", "global_label", "hierarchical_label", "text")
             for n in sexpr.children(editor.tree, kind) for at in [sexpr.values(n, "at")] if at]
    for s in sexpr.children(editor.tree, "symbol"):
        placed = _placed_unit(index, embedded, s)
        definition = embedded.get(str(sexpr.value(s, "lib_id", "")))
        if placed is None or definition is None:
            continue
        pts = [placed.to_canvas(x, y) for x, y in _local_points(definition, placed.unit, include_pins=False)]
        if pts:
            boxes.append(_bounds(pts))
        for prop in sexpr.children(s, "property"):
            at = sexpr.values(prop, "at")
            if len(at) >= 2 and _shown(prop):
                reads = (float(at[2]) if len(at) > 2 else 0.0) + placed.angle
                boxes.append(_centred_box(float(at[0]), float(at[1]), round(reads) % 180 == 90, str(prop[2]),
                                          _font_size(prop)))
    return boxes


def _power_spot(editor, index, net_before: dict, found, q: Point, d) -> tuple[Point, tuple] | None:
    """Where a power symbol for the pin at `q` stands clear, and the way it points; None if nowhere near.

    The symbol's own upright way first (a GND hanging down), on the pin or
    at the end of a short stub, then out along the pin, then the other side;
    never back over the part. A spot is clear when the body, the value text
    and the stub touch no text, part, other power symbol or wire.
    """
    lib_id, value = found
    occupied = _occupied(editor, index)
    geom = tidy.SheetGeometry.load(editor, index, net_before)
    taken = ({p for p, _ in geom.pins.values()} | set(geom.power_points)
             | {lab.at for lab in geom.labels})
    d = (round(d[0]), round(d[1]))
    upright = _upright(index, lib_id)
    sides = [e for e in (upright, d, (d[1], -d[0]), (-d[1], d[0])) if e != (-d[0], -d[1])]
    for e in dict.fromkeys(sides):
        for k in range(0 if e == d else 1, LABEL_STEPS + 1):
            at = (round(q[0] + e[0] * 2.54 * k, 4), round(q[1] + e[1] * 2.54 * k, 4))
            run = [(round(q[0] + e[0] * 1.27 * i, 4), round(q[1] + e[1] * 1.27 * i, 4)) for i in range(1, 2 * k + 1)]
            if any(p in taken or any(w.touches(p) for w in geom.wires) for p in run):
                break  # the stub would run into something: no further this way
            builder = editor._builder()
            placed = builder.add_power_symbol(index, lib_id, at, e, value=value, level_value=True)
            symbol = builder._symbols[-1]
            boxes = _power_extent(index, placed, symbol,
                                  next((p for p in sexpr.children(symbol, "property") if p[1] == "Value"), None))
            shrunk = [(b[0] + 0.05, b[1] + 0.05, b[2] - 0.05, b[3] - 0.05) for b in boxes]
            if any(_intersects(b, _bounds([w.a, w.b])) for w in geom.wires for b in shrunk):
                continue  # over another wire
            if k:
                x0, y0, x1, y1 = _bounds([q, at])
                shrunk.append((x0 - 0.1, y0 - 0.1, x1 + 0.1, y1 + 0.1))  # the stub, through no text
            if any(_intersects(b, o) for b in shrunk for o in occupied):
                continue
            return at, e
    return None


def _upright(index, lib_id: str) -> tuple[int, int]:
    """The way a power symbol points at angle 0 (a GND down, a +5V up)."""
    # The library pin's angle points from its end into the body (see add_power_symbol).
    a = math.radians(index.pins(lib_id)[0].angle)
    return (round(math.cos(a)), -round(math.sin(a)))




def _label_spot(editor, index, net_before: dict, q: Point, d) -> tuple[Point, tuple]:
    """Where a label on the pin at `q` reads clear of other text and parts, and the way it reads.

    On the pin itself if that is clear, else at the end of a short stub: out
    along the pin first, then to either side, up to LABEL_STEPS grid steps.
    """
    embedded = _embedded_definitions(editor.tree)
    boxes = [_text_box(float(at[0]), float(at[1]), float(at[2]) if len(at) > 2 else 0.0, str(n[1]))
             for kind in ("label", "global_label", "hierarchical_label", "text")
             for n in sexpr.children(editor.tree, kind) for at in [sexpr.values(n, "at")] if at]
    boxes += [b for s in sexpr.children(editor.tree, "symbol") if not (_reference(s) or "").startswith("#")
              for b in [_body_box(index, embedded, s)] if b]
    geom = tidy.SheetGeometry.load(editor, index, net_before)
    taken = {p for p, _ in geom.pins.values()} | set(geom.power_points)
    d = tuple(d)
    for e in (d, (d[1], -d[0]), (-d[1], d[0])):
        angle = LABEL_SIDE.get(e, (0, None))[0]
        for k in range(0 if e == d else 1, LABEL_STEPS + 1):
            at = (round(q[0] + e[0] * 2.54 * k, 4), round(q[1] + e[1] * 2.54 * k, 4))
            run = [(round(q[0] + e[0] * 1.27 * i, 4), round(q[1] + e[1] * 1.27 * i, 4)) for i in range(1, 2 * k + 1)]
            if any(p in taken or any(w.touches(p) for w in geom.wires) for p in run):
                break  # the stub would run into something: no further this way
            box = _text_box(at[0], at[1], angle, "N" * 6)  # room for a short net name
            if not any(_intersects(box, b) for b in boxes):
                return at, e
    return q, d


def _fallback_label(editor, index, net_before: dict, geom_before: SheetGeometry, net: str, q: Point, d,
                    cut: Cut, out: dict) -> None:
    text = net.lstrip("/") if net not in geom_before.global_nets else net
    at, e = _label_spot(editor, index, net_before, q, d)
    angle, justify = LABEL_SIDE.get(tuple(e), (0, ["left", "bottom"]))
    builder = editor._builder()
    if at != q:
        builder.add_wire(q, at)
        out["added_wires"] += 1
    if net in geom_before.global_nets:
        builder.add_global_label(net, at, angle, ["left"] if angle in (0, 90) else ["right"])
        kind = "global_label"
    else:
        builder.add_label(text, at, angle, justify)
        kind = "label"
    editor._merge(builder)
    out["fallbacks"].append({"net": net, "pin": list(cut.pin), "kind": kind})


def _alike(editor, index, moves: list[Move]) -> list[list[Move]]:
    """The moves grouped by offset: only parts shifted by the same one, unturned, move as one piece."""
    embedded = _embedded_definitions(editor.tree)
    groups: dict[object, list[Move]] = {}
    for k, move in enumerate(moves):
        offsets = set()
        for symbol in sexpr.children(editor.tree, "symbol"):
            if _reference(symbol) != move.reference or move.unit not in (None, _unit_of(symbol)):
                continue
            if old := _placed_unit(index, embedded, symbol):
                new = _new_placement(old, [move])
                turned = (new.angle % 360, new.mirror) != (old.angle % 360, old.mirror)
                offsets.add(k if turned else (round(new.x - old.x, 2), round(new.y - old.y, 2)))
        groups.setdefault(offsets.pop() if len(offsets) == 1 else k, []).append(move)
    return list(groups.values())


def move_and_verify(install, index, path, moves: list[dict], dry_run: bool = False,
                    pictures: bool = False, finish=None) -> dict:
    """Plan, apply, rejoin, then prove with kicad-cli (wiring.verify_and_write).

    `finish(editor)` may still change texts before the proof."""
    path = Path(path)
    editor = SchematicEditor.load(path)
    original = path.read_text(encoding="utf-8")
    project = wiring.begin_checks(install, path, original)
    net_before = wiring._netlist_of_text(install, original)
    geom_before = tidy.SheetGeometry.load(editor, index, net_before)
    specs = [Move.from_dict(m) for m in moves]
    out = {"moved": [], "carried": 0, "removed_wires": 0, "schematic": str(path), "added_wires": 0, "fallbacks": [],
           "power_symbols_added": 0, "audit_before": tidy.audit(geom_before)["totals"]}
    touched: list[Point] = []

    def step(group: list[Move]) -> None:
        geom = tidy.SheetGeometry.load(editor, index, net_before)
        plan = plan_moves(editor, index, geom, group)
        done = apply_moves(editor, index, geom, plan, group)
        out["moved"] += done["moved"]
        out["carried"] += done["carried"]
        out["removed_wires"] += done["removed_wires"]
        _reconnect(editor, index, plan, net_before, geom, out)
        touched.extend([*plan.moved_pins.values(), *plan.new_pins.values()])

    # Parts that move alike take the wiring between them along; the others go one after the
    # other, each rejoining the rest. One whose spot is still taken waits for the part there.
    waiting = _alike(editor, index, specs)
    while waiting:
        left = []
        for group in waiting:
            try:
                step(group)
            except ToolInputError:
                left.append(group)
        if len(left) == len(waiting):  # two swapping places, or a move that is refused: all at once
            step([m for group in left for m in group])
            break
        waiting = left
    if finish:
        finish(editor)
    geom_after = tidy.SheetGeometry.load(editor, index, net_before)
    out["audit_after"] = tidy.audit(geom_after)["totals"]
    if pictures:
        x0, y0, x1, y1 = _bounds(touched)
        box = (x0 - 15, y0 - 15, x1 + 15, y1 + 15)
        out["pictures"] = tuple(
            tidy_view.sheet_image(g, e, index, box, tidy_view.marks(tidy.audit(g, region=box)))
            for e, g in ((SchematicEditor.load(path), geom_before), (editor, geom_after)))
    return wiring.verify_and_write(install, path, editor, original, out, dry_run, project)
