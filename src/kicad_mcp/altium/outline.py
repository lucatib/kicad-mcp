"""The board's cut, freed of what Altium draws round it.

KiCad's import puts on Edge.Cuts the board outline and also every line of the
mechanical layers Altium marks as board or milling. A board drawn inside the
larger module it is part of then comes out as large as the module. Altium keeps
the real outline apart (Board6's vertices): drawings that cut nothing of it, or
reach well beyond it, go to Dwgs.User. Milling that overruns the edge stays.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from . import records

OVERRUN = 3.0       # mm a cutter may run past the edge; also how far a connector's origin may sit outside
TOUCH = 0.01        # mm between two ends that meet

_ITEM = re.compile(r"^\t\(gr_(line|arc|circle|rect|poly|curve)\n.*?^\t\)\n?", re.M | re.S)
_POINT = re.compile(r"\((start|end|mid|center|xy) ([-\d.]+) ([-\d.]+)\)")

Point = tuple[float, float]


def _chord(radius: float) -> float:
    """Degrees of arc a chord may span and stay within a fifth of TOUCH."""
    return math.degrees(2 * math.acos(1 - min(1.0, TOUCH / 5 / radius))) if radius > 0 else 360.0


def vertices(row: dict, origin: Point) -> list[Point]:
    """Board6's outline as points on the KiCad board; arcs become short chords."""
    def mm(key: str) -> float:
        return records._distance_mm(row.get(key, "")) or 0.0

    out: list[Point] = []
    i = 0
    while f"VX{i}" in row:
        here = (mm(f"VX{i}"), mm(f"VY{i}"))
        out.append(here)
        if row.get(f"KIND{i}", "0").strip() == "1":
            cx, cy, r = mm(f"CX{i}"), mm(f"CY{i}"), mm(f"R{i}")
            a, b = float(row.get(f"SA{i}", 0)), float(row.get(f"EA{i}", 0))
            if b <= a:
                b += 360
            steps = max(2, math.ceil((b - a) / _chord(r)))
            arc = [(cx + r * math.cos(t), cy + r * math.sin(t))
                   for t in (math.radians(a + (b - a) * k / steps) for k in range(steps + 1))]
            out += arc if math.dist(arc[0], here) <= math.dist(arc[-1], here) else arc[::-1]
        i += 1
    return [(origin[0] + x, origin[1] - y) for x, y in out]


def read(board_file: str | Path, origin: Point) -> list[Point]:
    """The outline a .PcbDoc keeps, on the KiCad board; [] when it has none."""
    ole = records._ole(Path(board_file))
    try:
        if not ole.exists("Board6/Data"):
            return []
        rows = records._pcb_rows(ole.openstream("Board6/Data").read())
    finally:
        ole.close()
    return vertices(rows[0], origin) if rows else []


def _distance(p: Point, polygon: list[Point]) -> float:
    """From a point to the nearest edge."""
    best = math.inf
    for (ax, ay), (bx, by) in zip(polygon, polygon[1:] + polygon[:1]):
        dx, dy = bx - ax, by - ay
        length = dx * dx + dy * dy
        t = max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / length)) if length else 0.0
        best = min(best, math.hypot(p[0] - ax - t * dx, p[1] - ay - t * dy))
    return best


def _inside(p: Point, polygon: list[Point]) -> bool:
    x, y = p
    odd = False
    for (ax, ay), (bx, by) in zip(polygon, polygon[1:] + polygon[:1]):
        if (ay > y) != (by > y) and x < ax + (y - ay) * (bx - ax) / (by - ay):
            odd = not odd
    return odd


def _beyond(p: Point, polygon: list[Point]) -> float:
    """How far outside the outline a point is; 0 inside it."""
    return 0.0 if _inside(p, polygon) else _distance(p, polygon)


def _points(kind: str, block: str) -> list[Point]:
    found = [(name, (float(x), float(y))) for name, x, y in _POINT.findall(block)]
    if kind == "circle":
        at = dict(found)
        (cx, cy), r = at["center"], math.dist(at["center"], at["end"])
        return [(cx + r, cy), (cx - r, cy), (cx, cy + r), (cx, cy - r)]
    points = [p for _, p in found]
    if kind == "rect":
        (ax, ay), (bx, by) = points[:2]
        return [(ax, ay), (bx, ay), (bx, by), (ax, by)]
    if kind == "line":
        (ax, ay), (bx, by) = points[:2]
        points.append(((ax + bx) / 2, (ay + by) / 2))
    return points


def _repeated(lines: list[tuple[int, list[Point]]]) -> list[int]:
    """Lines that lie along a longer one, or along an equal one before them."""
    kept: list[list[Point]] = []
    out = []
    for i, points in sorted(lines, key=lambda line: -math.dist(line[1][0], line[1][1])):
        if any(all(_distance(p, other[:2]) <= TOUCH for p in points) for other in kept):
            out.append(i)
        else:
            kept.append(points)
    return out


def _repeated_arcs(arcs: list[tuple[int, list[Point]]]) -> list[int]:
    """Arcs drawn over an equal one before them, whichever way round."""
    kept: list[list[Point]] = []
    out = []
    for i, points in arcs:
        if any(all(math.dist(p, q) <= 3 * TOUCH for p, q in zip(points, way))
               for other in kept for way in (other, other[::-1])):
            out.append(i)
        else:
            kept.append(points)
    return out


def clean(text: str, polygon: list[Point]) -> tuple[str, int]:
    """Move to Dwgs.User the Edge.Cuts drawings that are not this board's; how many moved."""
    if len(polygon) < 3:
        return text, 0
    items = [(m.start(), m.end(), _points(m.group(1), m.group(0))) for m in _ITEM.finditer(text)
             if '(layer "Edge.Cuts")' in m.group(0)]
    # Lines on the outline are kept, and join nothing: a module drawn round the board may touch them.
    loose = [i for i, (_, _, pts) in enumerate(items) if any(_distance(p, polygon) > TOUCH for p in pts)]
    if len(loose) == len(items):
        return text, 0              # KiCad's cut is not where the outline is: nothing to judge by
    group = {i: i for i in loose}

    def find(i: int) -> int:
        while group[i] != i:
            i = group[i]
        return i

    for n, i in enumerate(loose):
        for j in loose[n + 1:]:
            if any(math.dist(p, q) <= TOUCH for p in items[i][2] for q in items[j][2]):
                group[find(j)] = find(i)
    shapes: dict[int, list[int]] = {}
    for i in loose:
        shapes.setdefault(find(i), []).append(i)
    moved = []
    for members in shapes.values():
        points = [p for i in members for p in items[i][2]]
        cuts = any(_inside(p, polygon) and _distance(p, polygon) > TOUCH for p in points)
        if not cuts or max(_beyond(p, polygon) for p in points) > OVERRUN:
            moved += members
    held = [(i, item) for i, item in enumerate(items) if i not in moved]
    moved += _repeated([(i, pts) for i, (at, _, pts) in held if i not in group and text.startswith("\t(gr_line", at)])
    moved += _repeated_arcs([(i, pts) for i, (at, _, pts) in held if text.startswith("\t(gr_arc", at)])
    for i in sorted(moved, reverse=True):
        start, end, _ = items[i]
        text = text[:start] + text[start:end].replace('(layer "Edge.Cuts")', '(layer "Dwgs.User")') + text[end:]
    return text, len(moved)


def off_board(parts: list[tuple[str, float, float]], polygon: list[Point]) -> list[str]:
    """The parts Altium left parked beside the board."""
    if len(polygon) < 3:
        return []
    return sorted(ref for ref, x, y in parts if ref and _beyond((x, y), polygon) > OVERRUN)
