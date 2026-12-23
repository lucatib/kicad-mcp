"""Cut out of the board what Altium mills away.

Altium boards describe a slot as a board cutout, as a stroke as wide as the
cutter on a mechanical layer named "Milling", or both. KiCad's import turns
cutouts into Edge.Cuts contours and leaves the strokes as drawings, so those
slots are not cut. It also needs every contour closed and clear of the others:
one crossing (an L made of two slots, an outline drawn on two layers) and KiCad
takes the board as a plain rectangle, with no slot at all. Contours that are
fine stay as they are; the others are drawn again as one polygon.
"""

from __future__ import annotations

import math
import re
import uuid

from shapely.geometry import LineString, MultiPoint, Point, Polygon
from shapely.ops import polygonize, unary_union

from .outline import _ITEM, _POINT, TOUCH, Point as XY, _chord

CUTTER = 0.4        # mm; thinner lines on a milling layer are drawings, not a cutter's path
SLIVER = 0.1        # mm; a cutout and its milling path differ by less than this
NULL = 0.001        # mm; KiCad rejects shorter segments
_GAP = 0.006        # mm added round a contour to bridge its ends

_LAYER = re.compile(r'^\t\t\(\d+ "([^"]+)" user "([^"]*)"\)', re.M)
_MILLING = re.compile(r"\bmill(s|ing|ed)?\b|\broute tool path\b|\bfresatur[ae]\b", re.I)


def _path(kind: str, block: str) -> list[XY]:
    """The drawing as a polyline, arcs in short chords."""
    found = [(name, (float(x), float(y))) for name, x, y in _POINT.findall(block)]
    at = dict(found)
    if kind == "circle":
        (cx, cy), r = at["center"], math.dist(at["center"], at["end"])
        n = max(8, math.ceil(360 / _chord(r)))
        return [(cx + r * math.cos(math.tau * i / n), cy + r * math.sin(math.tau * i / n)) for i in range(n)] + \
               [(cx + r, cy)]
    if kind == "rect":
        (ax, ay), (bx, by) = at["start"], at["end"]
        return [(ax, ay), (bx, ay), (bx, by), (ax, by), (ax, ay)]
    if kind == "arc":
        return _arc(at["start"], at["mid"], at["end"])
    points = [p for _, p in found]
    return points + points[:1] if kind == "poly" else points


def _arc(a: XY, m: XY, b: XY) -> list[XY]:
    d = 2 * (a[0] * (m[1] - b[1]) + m[0] * (b[1] - a[1]) + b[0] * (a[1] - m[1]))
    if abs(d) < 1e-9:
        return [a, m, b]
    sa, sm, sb = (p[0] ** 2 + p[1] ** 2 for p in (a, m, b))
    cx = (sa * (m[1] - b[1]) + sm * (b[1] - a[1]) + sb * (a[1] - m[1])) / d
    cy = (sa * (b[0] - m[0]) + sm * (a[0] - b[0]) + sb * (m[0] - a[0])) / d
    r = math.dist((cx, cy), a)
    first, mid, last = (math.atan2(p[1] - cy, p[0] - cx) for p in (a, m, b))
    sweep = (last - first) % math.tau
    if (mid - first) % math.tau > sweep:
        sweep -= math.tau
    n = max(2, math.ceil(math.degrees(abs(sweep)) / _chord(r)))
    return [a] + [(cx + r * math.cos(first + sweep * i / n), cy + r * math.sin(first + sweep * i / n))
                  for i in range(1, n)] + [b]


def _polygons(shape) -> list[Polygon]:
    return [g for g in getattr(shape, "geoms", [shape]) if isinstance(g, Polygon) and not g.is_empty]


def _groups(paths: dict[int, list[XY]]) -> list[tuple[list[int], Polygon]]:
    """Drawings that touch, with what they enclose; nothing when they do not close."""
    out = []
    lines = {i: LineString(p) for i, p in paths.items()}
    for band in _polygons(unary_union([g.buffer(_GAP) for g in lines.values()])):
        members = [i for i, g in lines.items() if band.intersects(Point(g.coords[0]))]
        area = max(_polygons(Polygon(band.exterior).buffer(-_GAP, join_style="mitre")),
                   key=lambda g: g.area, default=Polygon())
        out.append((members, area if area.area > TOUCH else Polygon()))
    return out


def _single(paths: list[list[XY]], area: float) -> bool:
    """Whether the drawings are one contour round that area, crossing nothing."""
    if any(LineString(p).length <= TOUCH for p in paths):
        return False                # between two arcs KiCad takes such a step for a crossing
    ends: list[XY] = []

    def snap(p: XY) -> XY:
        for q in ends:
            if math.dist(p, q) <= TOUCH:
                return q
        ends.append(p)
        return p

    lines = [LineString([snap(p[0]), *p[1:-1], snap(p[-1])]) for p in paths]
    faces = list(polygonize(unary_union(lines)))
    length = sum(g.length for g in lines)
    return (len(faces) == 1 and abs(faces[0].exterior.length - length) <= 2 * TOUCH
            and abs(faces[0].area - area) <= TOUCH * length)


def _strokes(text: str, board: Polygon) -> list[Polygon]:
    """What the cutter removes along each path that enters the board."""
    layers = {name for name, user in _LAYER.findall(text) if name != "Edge.Cuts" and _MILLING.search(user)}
    out = []
    for m in _ITEM.finditer(text):
        layer = re.search(r'\(layer "([^"]+)"\)', m.group(0))
        width = re.search(r"\(width ([\d.]+)\)", m.group(0))
        if not layer or layer.group(1) not in layers or not width or float(width.group(1)) < CUTTER:
            continue
        radius = float(width.group(1)) / 2
        path = LineString(_path(m.group(1), m.group(0)))
        # A path along the edge frees the board from its panel: it takes nothing from the board.
        if path.intersects(board.buffer(-radius - TOUCH)):
            out.append(path.buffer(radius, quad_segs=24))
    return out


def _drawn(ring) -> str:
    points = list(LineString(ring.coords).simplify(0.001).coords)[:-1]
    shape = "".join(f"\n\t\t\t(xy {round(x, 6)} {round(y, 6)})" for x, y in points)
    return (f"\t(gr_poly\n\t\t(pts{shape}\n\t\t)\n\t\t(stroke\n\t\t\t(width 0.05)\n\t\t\t(type solid)\n\t\t)\n"
            f'\t\t(fill no)\n\t\t(layer "Edge.Cuts")\n\t\t(uuid "{uuid.uuid5(uuid.NAMESPACE_URL, shape)}")\n\t)\n')


def cut(text: str, outline: list[XY], parts: list[XY] | tuple = ()) -> tuple[str, int]:
    """The board with its milling cut out, and how many contours were drawn again.

    `outline` is the board's own, from Altium; `parts` are where its components
    sit: a piece a closed path frees falls out unless one is on it.
    """
    if len(outline) < 3:
        return text, 0
    board = Polygon(outline).buffer(0)
    if len(_polygons(board)) != 1:
        return text, 0
    items = [(m.start(), m.end(), _path(m.group(1), m.group(0))) for m in _ITEM.finditer(text)
             if '(layer "Edge.Cuts")' in m.group(0)]
    paths = {i: path for i, (_, _, path) in enumerate(items)}
    gone = {i for i, path in paths.items() if LineString(path).length < NULL}
    border = board.exterior.buffer(TOUCH)
    edge = [i for i, path in paths.items() if i not in gone and border.covers(MultiPoint(path))
            and border.covers(LineString(path))]
    if not edge:
        return text, 0              # KiCad's cut is not where the outline is: nothing to judge by
    groups = _groups({i: path for i, path in paths.items() if i not in gone and i not in edge})

    cuts = [area for _, area in groups if not area.is_empty]
    drawn = unary_union(cuts)
    cuts += [s for s in _strokes(text, board) if not s.difference(drawn).buffer(-SLIVER / 2).is_empty]
    carrying = [Point(p) for p in parts]
    removed = unary_union([Polygon(g.exterior, [r for r in g.interiors
                                                if any(Polygon(r).contains(p) for p in carrying)])
                           for g in _polygons(unary_union(cuts))])

    fresh = []
    inner = board.buffer(-TOUCH)
    holes = [g for g in _polygons(removed) if inner.covers(g)]
    notches = [g for g in _polygons(removed) if not inner.covers(g) and g.intersection(board).area > TOUCH]
    if notches or not _single([paths[i] for i in edge], board.area):
        gone.update(edge)
        left = _polygons(board.difference(unary_union(notches)))
        fresh += [r for g in left if g.area > 1 for r in (g.exterior, *g.interiors)]
    kept = set()
    for hole in holes:
        same = next((n for n, (members, area) in enumerate(groups)
                     if not hole.interiors and hole.symmetric_difference(area).area <= TOUCH * hole.length
                     and _single([paths[i] for i in members], area.area)), None)
        if same is None:
            fresh += [hole.exterior, *hole.interiors]
        else:
            kept.add(same)
    for n, (members, area) in enumerate(groups):
        if n not in kept:           # also what closes nothing: KiCad would reject the outline for it
            gone.update(members)
    if not gone and not fresh:
        return text, 0
    end = text.rindex(")")
    text = text[:end] + "".join(_drawn(r) for r in fresh) + text[end:]
    for i in sorted(gone, reverse=True):
        start, stop, _ = items[i]
        text = text[:start] + text[start:stop].replace('(layer "Edge.Cuts")', '(layer "Dwgs.User")') + text[stop:]
    return text, len(fresh)
