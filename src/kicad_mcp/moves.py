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

from dataclasses import dataclass, field

from . import sexpr
from .editor import _embedded_definitions, _placed_unit, _reference
from .errors import ToolInputError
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
        if mirror not in (None, "x", "y"):
            raise ToolInputError(f"Move of {ref}: mirror must be 'x', 'y' or null.")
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


def _unit_of(symbol) -> int:
    return int(sexpr.value(symbol, "unit", 1) or 1)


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
        for pin in placed.pins if placed else []:
            plan.moved_pins[(placed.reference, pin.number)] = _key(placed.pin_point(pin))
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
    while True:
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
