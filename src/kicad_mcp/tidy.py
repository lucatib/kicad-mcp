"""How a drawn sheet reads: its wiring per net, and where it is ugly.

`SheetGeometry` is the sheet as drawn -- wires grouped into connected pieces
by KiCad's rule (a wire end, pin, label or junction lying on a wire joins
it; a plain crossing does not), each piece named by the net kicad-cli's
netlist gives its pins. `audit` measures what makes a sheet hard to read:
crossings, wires that detour, nets split into pieces joined by labels, and
parts far from what they connect to.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from . import sexpr
from .editor import _embedded_definitions, _on_segment, _placed_unit, _wire_ends
from .symbols import SymbolIndex

Point = tuple[float, float]
Box = tuple[float, float, float, float]


def _key(p) -> Point:
    return (round(float(p[0]), 2), round(float(p[1]), 2))


@dataclass
class Wire:
    node: list
    a: Point
    b: Point
    piece: int = -1
    net: str | None = None

    @property
    def length(self) -> float:
        return abs(self.a[0] - self.b[0]) + abs(self.a[1] - self.b[1]) if self.orthogonal else \
            math.hypot(self.a[0] - self.b[0], self.a[1] - self.b[1])

    @property
    def horizontal(self) -> bool:
        return self.a[1] == self.b[1]

    @property
    def vertical(self) -> bool:
        return self.a[0] == self.b[0]

    @property
    def orthogonal(self) -> bool:
        return self.horizontal or self.vertical

    def touches(self, p: Point) -> bool:
        """`p` is an end of this wire or lies along it."""
        if p == self.a or p == self.b:
            return True
        if self.horizontal:
            return p[1] == self.a[1] and min(self.a[0], self.b[0]) < p[0] < max(self.a[0], self.b[0])
        if self.vertical:
            return p[0] == self.a[0] and min(self.a[1], self.b[1]) < p[1] < max(self.a[1], self.b[1])
        return _on_segment(p, self.a, self.b)

    def interior(self, p: Point) -> bool:
        return p not in (self.a, self.b) and self.touches(p)


@dataclass
class Label:
    node: list
    at: Point
    kind: str  # label, global_label, hierarchical_label
    text: str


@dataclass
class SheetGeometry:
    wires: list[Wire] = field(default_factory=list)
    labels: list[Label] = field(default_factory=list)
    junctions: set[Point] = field(default_factory=set)
    #: (reference, pin number) -> (point, outward direction), parts only
    pins: dict[tuple[str, str], tuple[Point, tuple[int, int]]] = field(default_factory=dict)
    #: (reference, pin number) -> net name, from the netlist
    pin_nets: dict[tuple[str, str], str] = field(default_factory=dict)
    #: pin points of power symbols (#PWR...)
    power_points: set[Point] = field(default_factory=set)
    #: pin point -> outward direction of the other "#" symbols (PWR_FLAG...):
    #: not in the netlist, but they hang on a net's wiring all the same
    flag_pins: dict[Point, tuple[int, int]] = field(default_factory=dict)
    power_nets: set[str] = field(default_factory=set)
    global_nets: set[str] = field(default_factory=set)
    #: piece id -> net name (None when no part pin names it)
    piece_nets: dict[int, str | None] = field(default_factory=dict)

    @classmethod
    def load(cls, editor, index: SymbolIndex, netlist: dict) -> "SheetGeometry":
        tree = editor.tree
        geom = cls()
        for net in netlist["nets"]:
            for node in net["nodes"]:
                geom.pin_nets[(node["reference"], node["pin"])] = net["name"]

        embedded = _embedded_definitions(tree)
        for symbol in sexpr.children(tree, "symbol"):
            placed = _placed_unit(index, embedded, symbol)
            if placed is None:
                continue
            for pin in placed.pins:
                point = _key(placed.pin_point(pin))
                if placed.reference.startswith("#PWR"):
                    geom.power_points.add(point)
                    continue
                dx, dy = placed.pin_outward(pin)
                if placed.reference.startswith("#"):
                    geom.flag_pins[point] = (round(dx), round(dy))
                else:
                    geom.pins[(placed.reference, pin.number)] = (point, (round(dx), round(dy)))

        for w in sexpr.children(tree, "wire"):
            ends = [_key(e) for e in _wire_ends(w)]
            if len(ends) == 2 and ends[0] != ends[1]:
                geom.wires.append(Wire(w, ends[0], ends[1]))
        geom.junctions = {_key(sexpr.values(j, "at")) for j in sexpr.children(tree, "junction")}
        for kind in ("label", "global_label", "hierarchical_label"):
            for n in sexpr.children(tree, kind):
                geom.labels.append(Label(n, _key(sexpr.values(n, "at")), kind, str(n[1])))

        geom._group()
        geom._name()
        return geom

    # --- pieces ------------------------------------------------------------

    def _group(self) -> None:
        parent = list(range(len(self.wires)))

        def find(i: int) -> int:
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i

        def union(i: int, j: int) -> None:
            parent[find(i)] = find(j)

        for i, w in enumerate(self.wires):
            for j in range(i + 1, len(self.wires)):
                v = self.wires[j]
                if (v.touches(w.a) or v.touches(w.b) or w.touches(v.a) or w.touches(v.b)
                        or any(w.touches(p) and v.touches(p) for p in self.junctions)):
                    union(i, j)
        for i, w in enumerate(self.wires):
            w.piece = find(i)

    def pieces_at(self, p: Point) -> set[int]:
        return {w.piece for w in self.wires if w.touches(p)}

    def _name(self) -> None:
        for (ref, number), (point, _) in self.pins.items():
            net = self.pin_nets.get((ref, number))
            for piece in self.pieces_at(point):
                if net and not self.piece_nets.get(piece):
                    self.piece_nets[piece] = net
        for w in self.wires:
            self.piece_nets.setdefault(w.piece, None)
            w.net = self.piece_nets[w.piece]
        for point in self.power_points:
            self.power_nets |= {n for n in (self.net_at(point),) if n}
        for label in self.labels:
            if label.kind == "global_label":
                self.global_nets |= {n for n in (self.net_at(label.at),) if n}

    def net_at(self, p: Point) -> str | None:
        """The net of whatever connects at `p`: a part pin there, or a piece through it."""
        for (ref, number), (point, _) in self.pins.items():
            if point == p and (ref, number) in self.pin_nets:
                return self.pin_nets[(ref, number)]
        for piece in self.pieces_at(p):
            if self.piece_nets.get(piece):
                return self.piece_nets[piece]
        return None

    def net_pieces(self, net: str) -> list[set[Point]]:
        """The net's drawn pieces and bare pins, each as the points it covers."""
        groups: dict[object, set[Point]] = {}
        for w in self.wires:
            if w.net == net:
                groups.setdefault(w.piece, set()).update((w.a, w.b))
        for (ref, number), (point, _) in self.pins.items():
            if self.pin_nets.get((ref, number)) != net:
                continue
            on = self.pieces_at(point)
            if on:
                for piece in on:
                    groups.setdefault(piece, set()).add(point)
            else:
                groups.setdefault(("pin", point), set()).add(point)
        return list(groups.values())


# --- the audit -------------------------------------------------------------


def _inside(p: Point, box: Box | None) -> bool:
    return box is None or (box[0] <= p[0] <= box[2] and box[1] <= p[1] <= box[3])


def _manhattan(p: Point, q: Point) -> float:
    return abs(p[0] - q[0]) + abs(p[1] - q[1])


def _tree_length(points: list[Point]) -> float:
    """Rectilinear minimum spanning tree length (Prim)."""
    if len(points) < 2:
        return 0.0
    left = list(points[1:])
    best = {p: _manhattan(points[0], p) for p in left}
    total = 0.0
    while left:
        p = min(left, key=best.__getitem__)
        total += best.pop(p)
        left.remove(p)
        for q in left:
            best[q] = min(best[q], _manhattan(p, q))
    return total


def _distance(a: set[Point], b: set[Point]) -> float:
    return min(math.hypot(p[0] - q[0], p[1] - q[1]) for p in a for q in b)


def crossings(geom: SheetGeometry) -> list[dict]:
    found = []
    horizontal = [w for w in geom.wires if w.horizontal and not w.vertical]
    vertical = [w for w in geom.wires if w.vertical and not w.horizontal]
    for h in horizontal:
        for v in vertical:
            if h.piece == v.piece:
                continue
            p = (v.a[0], h.a[1])
            if h.interior(p) and v.interior(p) and p not in geom.junctions:
                if h.net is not None and h.net == v.net:
                    continue
                found.append({"nets": sorted([h.net or "?", v.net or "?"]), "at": [p[0], p[1]]})
    return sorted(found, key=lambda c: (c["at"][0], c["at"][1]))


def audit(geom: SheetGeometry, region: Box | None = None, max_items: int = 50,
          detour: float = 1.5, long_run: float = 50.0, label_reach: float = 40.0) -> dict:
    cross = crossings(geom)

    long_wires: dict[str, dict] = {}
    by_piece: dict[int, list[Wire]] = {}
    for w in geom.wires:
        by_piece.setdefault(w.piece, []).append(w)
    for piece, wires in by_piece.items():
        net = geom.piece_nets.get(piece)
        if net is None or net in geom.power_nets:
            continue
        points = sorted({p for (ref, n), (p, _) in geom.pins.items() if any(w.touches(p) for w in wires)})
        length = sum(w.length for w in wires)
        tree = _tree_length(points)
        ratio = length / tree if tree else 0.0
        longest = max(w.length for w in wires)
        if (ratio > detour or longest > long_run) and any(
                _inside(w.a, region) or _inside(w.b, region) for w in wires):
            entry = {"net": net, "length_mm": round(length, 2), "tree_mm": round(tree, 2),
                     "detour": round(ratio, 2),
                     "runs": [[list(w.a), list(w.b)] for w in wires]}
            if net not in long_wires or entry["detour"] > long_wires[net]["detour"]:
                long_wires[net] = entry

    nets = sorted({n for n in geom.pin_nets.values()})
    joins, joined = [], 0
    for net in nets:
        if net in geom.power_nets or net in geom.global_nets:
            continue
        pieces = geom.net_pieces(net)
        if len(pieces) < 2:
            continue
        joined += 1
        reach = max(_distance(p, set().union(*(q for q in pieces if q is not p))) for p in pieces)
        if reach <= label_reach and any(_inside(p, region) for piece in pieces for p in piece):
            labels = [lab.text for lab in geom.labels if lab.kind == "label" and geom.net_at(lab.at) == net]
            joins.append({"net": net, "pieces": len(pieces), "labels": len(labels),
                          "reach_mm": round(reach, 2)})

    far: dict[str, float] = {}
    inside_refs: set[str] = set()
    for (ref, number), (point, _) in geom.pins.items():
        net = geom.pin_nets.get((ref, number))
        if not net or net in geom.power_nets:
            continue
        others = [p for (r, n), (p, _) in geom.pins.items() if r != ref and geom.pin_nets.get((r, n)) == net]
        if not others:
            continue
        far[ref] = far.get(ref, 0.0) + min(_manhattan(point, q) for q in others)
        if _inside(point, region):
            inside_refs.add(ref)
    far_parts = sorted(({"reference": r, "distance_mm": round(d, 2)} for r, d in far.items()
                        if region is None or r in inside_refs),
                       key=lambda e: -e["distance_mm"])

    return {
        "totals": {
            "crossings": len(cross),
            "wire_length_mm": round(sum(w.length for w in geom.wires), 2),
            "local_labels": sum(1 for lab in geom.labels if lab.kind == "label"),
            "label_joined_nets": joined,
        },
        "crossings": [c for c in cross if _inside(tuple(c["at"]), region)][:max_items],
        "long_wires": sorted(long_wires.values(), key=lambda e: -e["detour"])[:max_items],
        "label_joins": sorted(joins, key=lambda e: e["reach_mm"])[:max_items],
        "far_parts": far_parts[:max_items],
    }
