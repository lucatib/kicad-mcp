"""How easily a drawn sheet is read: texts and parts on top of each other, parts drawn backwards.

`review` looks at the sheet as KiCad draws it. Every shown text has the box its
letters take; an `overlap` is a text on another text, on a part it does not
belong to, or on a wire or pin, two parts on each other, or a wire through a part. A part is
`backwards` when its signal enters on the right and leaves on the left.
The same numbers are schematic_audit's report, the layout's own criterion and
what the tests ask to be zero.
"""

from __future__ import annotations

from dataclasses import dataclass

from . import sexpr, wiring
from .editor import (
    _bounds,
    _embedded_definitions,
    _intersects,
    _local_points,
    _placed_unit,
    _reference,
    _wire_ends,
)

Box = tuple[float, float, float, float]

# Widths in KiCad's own font, in units of the text's size.
_WIDTHS = {c: w for chars, w in (("ijI,.:;'!`", 0.48), ("l", 0.53), ("ft^", 0.57), ("r", 0.62), ("()[]", 0.67),
                                 (" _", 0.77), ("JTyv*", 0.77), ("ksxzL", 0.81), ("ceAFVY?", 0.86),
                                 ("abdghnopquE", 0.91), ("mM%W&+-=<>@~", 1.25)) for c in chars}
_OTHER = 1.05
LINE = 1.62         # from one line of a note to the next, in text sizes
TOUCH = 0.1         # mm two things may share before they count as on top of each other

# What the pins of common parts are called, where the signal comes in and where it goes out.
_IN = {"B", "G", "IN", "VIN", "VI", "+", "IN+", "IN-"}
_OUT = {"C", "D", "OUT", "VOUT", "VO"}


def text_width(text: str, size: float = 1.27) -> float:
    return sum(_WIDTHS.get(c, _OTHER) for c in text) * size


def _size(node) -> float:
    font = sexpr.child(sexpr.child(node, "effects") or [], "font")
    return float((sexpr.values(font, "size") if font else None or [1.27])[0])


def _justify(node) -> set[str]:
    return {str(j) for j in sexpr.values(sexpr.child(node, "effects") or [], "justify")}


def _run(at, way: tuple[int, int], back: float, long: float, up: float, down: float) -> Box:
    """The box of a line of text along `way` from `at`, reaching `up` above its line and `down` below it."""
    a = (at[0] - way[0] * back, at[1] - way[1] * back)
    b = (at[0] + way[0] * (long - back), at[1] + way[1] * (long - back))
    x0, y0, x1, y1 = _bounds([a, b])
    return (x0, y0 - up, x1, y1 + down) if way[0] else (x0 - up, y0, x1 + down, y1)


def label_box(node) -> Box:
    """Where a label's letters are: over its anchor's line, or round it in a global label's outline."""
    at = [float(v) for v in sexpr.values(node, "at")]
    size, words = _size(node), _justify(node)
    upright = len(at) > 2 and round(at[2]) % 180 == 90
    way = (0, -1) if upright else (1, 0)
    if "right" in words:
        way = (-way[0], -way[1])
    long = text_width(str(node[1]), size)
    if str(node[0]) == "label":
        return _run(at, way, 0.0, long, size * 1.35, -size * 0.3)
    return _run(at, way, 0.0, long + 2 * size, size * 0.8, size * 0.8)


def note_box(node) -> Box:
    at = [float(v) for v in sexpr.values(node, "at")]
    size, words = _size(node), _justify(node)
    lines = str(node[1]).split("\n")
    w, h = max(text_width(s, size) for s in lines), size * (1.1 + LINE * (len(lines) - 1))
    if len(at) > 2 and round(at[2]) % 180 == 90:
        w, h = h, w
    x = at[0] - (0 if "left" in words else w if "right" in words else w / 2)
    y = at[1] - (0 if "top" in words else h if "bottom" in words else h / 2)
    return (x, y, x + w, y + h)


def field_text_box(placed, prop) -> Box:
    at = [float(v) for v in sexpr.values(prop, "at")]
    way = wiring.drawn_way(placed, upright=len(at) > 2 and round(at[2]) % 180 == 90)
    size, words = _size(prop), _justify(prop)
    long = text_width(str(prop[2]), size)
    back = 0.0 if "left" in words else long if "right" in words else long / 2
    return _run(at, way, back, long, size * 0.55, size * 0.55)


def flow(pins, at) -> int:
    """1 where a part's signal runs left to right, -1 right to left, 0 if its pins do not say. `at(pin)` is the pin's x."""
    ins = [at(p) for p in pins if p.name.upper() in _IN or p.electrical_type == "input"]
    outs = [at(p) for p in pins if p.name.upper() in _OUT or p.electrical_type in ("output", "power_out")]
    if not ins or not outs:
        return 0
    step = sum(outs) / len(outs) - sum(ins) / len(ins)
    return 0 if abs(step) < 0.1 else 1 if step > 0 else -1


def part_flow(placed) -> int:
    """`flow` of a part as placed; an optocoupler's goes from its diode to its transistor."""
    if placed.lib_id.startswith("Isolator:") and len(placed.pins) == 4:
        side = {p.number: placed.pin_point(p)[0] for p in placed.pins}
        if set(side) == set("1234"):
            step = side["3"] + side["4"] - side["1"] - side["2"]
            return 0 if abs(step) < 0.1 else 1 if step > 0 else -1
    return flow(placed.pins, lambda p: placed.pin_point(p)[0])


def backwards(placed) -> bool:
    """Turned round by whoever drew it: unmirrored and at the library's angle it reads left to right."""
    from dataclasses import replace  # noqa: PLC0415
    return part_flow(placed) < 0 and part_flow(replace(placed, angle=0.0, mirror=None)) > 0


@dataclass
class _Thing:
    kind: str           # text, part, wire
    name: str
    box: Box
    owner: int = 0      # the symbol a field or a pin belongs to
    points: tuple = ()  # a part's pin points


def _things(editor, index) -> tuple[list[_Thing], list]:
    tree = editor.tree
    embedded = _embedded_definitions(tree)
    out, parts = [], []
    for kind in ("label", "global_label", "hierarchical_label"):
        out += [_Thing("text", f"label {n[1]}", label_box(n)) for n in sexpr.children(tree, kind)]
    out += [_Thing("text", "note " + str(n[1]).split("\n")[0][:30], note_box(n)) for n in sexpr.children(tree, "text")]
    for symbol in sexpr.children(tree, "symbol"):
        placed = _placed_unit(index, embedded, symbol)
        definition = embedded.get(str(sexpr.value(symbol, "lib_name", "") or sexpr.value(symbol, "lib_id", "")))
        if placed is None or definition is None:
            continue
        ref = _reference(symbol) or "?"
        points = tuple((round(x, 2), round(y, 2)) for x, y in map(placed.pin_point, placed.pins))
        shown = [p for p in sexpr.children(symbol, "property")
                 if len(p) > 2 and str(p[2]).strip() and sexpr.child(p, "at") and not wiring._hidden(p)]
        name = next((f"{p[2]} symbol" for p in shown if p[1] == "Value"), ref) if ref.startswith("#") else ref
        pts = [placed.to_canvas(x, y) for x, y in _local_points(definition, placed.unit, include_pins=False)]
        if pts:
            box = _bounds(pts)
            if ref.startswith("#"):  # one thing with its name
                box = _bounds([c for b in [box, *(field_text_box(placed, p) for p in shown)] for c in (b[:2], b[2:])])
            out.append(_Thing("part", name, box, id(symbol), points))
        for pin in placed.pins:
            x, y = placed.pin_point(pin)
            dx, dy = placed.pin_outward(pin)
            out.append(_Thing("wire", f"pin {pin.number} of {name}",
                              _bounds([(x, y), (x - dx * pin.length, y - dy * pin.length)]), id(symbol)))
        if not ref.startswith("#"):
            out += [_Thing("text", f"{p[1].lower()} {p[2]} of {ref}", field_text_box(placed, p), id(symbol)) for p in shown]
            parts.append(placed)
    out += [_Thing("wire", "a wire", _bounds(_wire_ends(w))) for w in sexpr.children(tree, "wire")]
    return out, parts


def extent(editor, index) -> Box | None:
    """The box around everything drawn on the sheet."""
    boxes = [t.box for t in _things(editor, index)[0]]
    boxes += [_bounds([tuple(map(float, p[1:3])) for p in sexpr.children(sexpr.child(n, "pts") or [], "xy")])
              for n in sexpr.children(editor.tree, "polyline")]
    boxes += [_bounds([tuple(map(float, sexpr.values(n, k))) for k in ("start", "end")])
              for n in sexpr.children(editor.tree, "rectangle")]
    return _bounds([c for b in boxes for c in (b[:2], b[2:])]) if boxes else None


def _on(a: Box, b: Box) -> bool:
    return _intersects((a[0] + TOUCH, a[1] + TOUCH, a[2] - TOUCH, a[3] - TOUCH), b)


def _shrunk(b: Box) -> Box:
    return (b[0] + 0.2, b[1] + 0.2, b[2] - 0.2, b[3] - 0.2)


def _near(p, b: Box) -> bool:
    return b[0] - 0.01 <= p[0] <= b[2] + 0.01 and b[1] - 0.01 <= p[1] <= b[3] + 0.01


def _clash(a: _Thing, b: _Thing) -> bool:
    kinds = {a.kind, b.kind}
    if kinds == {"part", "wire"}:  # a wire drawn through a part, not one that ends on its pin
        part, wire = (a, b) if a.kind == "part" else (b, a)
        return not wire.owner and not any(_near(p, wire.box) for p in part.points) and _on(_shrunk(part.box), wire.box)
    if "text" not in kinds and kinds != {"part"}:
        return False
    if a.owner and a.owner == b.owner and "part" in kinds:
        return False  # a value inside its own part, as libraries draw them
    if kinds == {"part"} and set(a.points) & set(b.points):
        return False  # a supply symbol right on a pin
    return _on(a.box, b.box) if a.kind != "wire" else _on(b.box, a.box)


def review(editor, index, region: Box | None = None, max_items: int = 50) -> dict:
    """{"totals": {"overlaps", "backwards"}, "overlaps": [{"what", "at"}], "backwards": [references]}"""
    things, parts = _things(editor, index)
    things.sort(key=lambda t: t.box[0])
    found = []
    for i, a in enumerate(things):
        for b in things[i + 1:]:
            if b.box[0] > a.box[2]:
                break
            if _clash(a, b):
                x = (max(a.box[0], b.box[0]) + min(a.box[2], b.box[2])) / 2
                y = (max(a.box[1], b.box[1]) + min(a.box[3], b.box[3])) / 2
                found.append({"what": sorted([a.name, b.name]), "at": [round(x, 2), round(y, 2)]})
    unique = {}
    for f in found:  # one text over a wire and the pin it ends on is one thing to mend
        unique.setdefault((tuple(w for w in f["what"] if w != "a wire" and not w.startswith("pin ")) or tuple(f["what"]),
                           *(() if not any(w == "a wire" or w.startswith("pin ") for w in f["what"]) else ("wire",))), f)
    found = list(unique.values())
    turned = [p for p in parts if backwards(p)]

    def inside(x, y) -> bool:
        return region is None or region[0] <= x <= region[2] and region[1] <= y <= region[3]

    return {"totals": {"overlaps": len(found), "backwards": len(turned)},
            "overlaps": [f for f in found if inside(*f["at"])][:max_items],
            "backwards": sorted(p.reference for p in turned if inside(p.x, p.y))[:max_items]}
