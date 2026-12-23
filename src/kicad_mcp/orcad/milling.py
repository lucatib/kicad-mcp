"""Slots an OrCAD Layout board asks its manufacturer to mill.

Layout has no object for a slot: the designer draws its contour on a drawing
layer and writes a note, "ASOLA 1700X100 mils DA FRES". A drawn rectangle of
the size a note gives is cut. What only looks like a slot (a stroke as wide as
a cutter, or a long rectangle, that keeps clear of every track) is reported.
"""

from __future__ import annotations

import re

from shapely.geometry import LineString, Polygon
from shapely.ops import polygonize, unary_union
from shapely.strtree import STRtree

from . import layout as lay

MIL = lay.UNITS_PER_MIL
CUTTER = 30 * MIL       # the thinnest stroke taken for a cutter's path
FIT = 5 * MIL           # between a drawn contour and the size in its note

_WORD = re.compile(r"asol[ae]|fres(?:at|ar|$|\b)|\bmill(?:ed|ing)?\b|\bslots?\b|cut-?outs?|\brout(?:ed|ing)\b", re.I)
_SIZE = re.compile(r"(\d+(?:[.,]\d+)?)\s*[x*]\s*(\d+(?:[.,]\d+)?)", re.I)


def _notes(board: lay.Layout) -> list[tuple[str, list[tuple[float, float]]]]:
    """Notes about milling, with the sizes they give in database units, longer side first."""
    out = []
    for t in board.texts:
        if t.parent == 0 and _WORD.search(t.text):
            unit = MIL / 0.0254 if re.search(r"\d\s*mm\b", t.text, re.I) else MIL
            sizes = [tuple(sorted((float(a.replace(",", ".")) * unit, float(b.replace(",", ".")) * unit), reverse=True))
                     for a, b in _SIZE.findall(t.text)]
            out.append((t.text, sizes))
    return out


def _sides(face: Polygon) -> tuple[float, float] | None:
    """A rectangle's longer and shorter side; None for another shape."""
    box = face.minimum_rotated_rectangle
    if not isinstance(box, Polygon) or face.area < 0.97 * box.area:
        return None
    a, b, c = list(box.exterior.coords)[:3]
    sides = sorted((LineString([a, b]).length, LineString([b, c]).length), reverse=True)
    return sides[0], sides[1]


def find(board: lay.Layout, outline: list) -> tuple[list[list[tuple[float, float]]], list[str]]:
    """Contours to cut, in Layout's coordinates, and what a person should look at."""
    if len(outline) < 3:
        return [], []
    edge = Polygon(outline).buffer(0)
    paths = []
    for o in board.obstacles:
        if o.parent == 0 and o.kind in (lay.OB_DETAIL, lay.OB_FREE) and not o.net and len(o.points) > 1 \
                and not any(p[2] for p in o.points):
            path = LineString([p[:2] for p in o.points])
            if path.length and edge.buffer(-FIT).covers(path):
                paths.append((o, path))
    faces = [(f, s) for f in polygonize(unary_union([p for _, p in paths])) if (s := _sides(f))] if paths else []
    notes = _notes(board)

    cuts, look = [], []
    for text, sizes in notes:
        fits = [f for f, s in faces if any(abs(s[0] - w) <= FIT and abs(s[1] - h) <= FIT for w, h in sizes)]
        cuts += [f for f in fits if not any(f.equals(c) for c in cuts)]
        if not fits:
            look.append(f"note without a contour of its size: {text}")

    tracks = [LineString([(a.x, a.y), (b.x, b.y)]).buffer(a.width / 2)
              for t in board.tracks for a, b in zip(t.vertices, t.vertices[1:]) if a.width and (a.x, a.y) != (b.x, b.y)]
    tree = STRtree(tracks)

    def clear(shape) -> bool:
        return not len(tree.query(shape, predicate="intersects"))

    def where(shape) -> str:
        x, y = shape.centroid.coords[0]
        x0, _, _, y1 = edge.bounds
        return f"{(x - x0) * lay.MM_PER_UNIT:.1f}, {(y1 - y) * lay.MM_PER_UNIT:.1f} mm from the board's top left corner"

    drawings = [(o, p) for o, p in paths if o.layer not in ("SSTOP", "SSBOT", "ASYTOP", "ASYBOT")
                and o.layer[:2] not in ("SM", "SP")]
    wide = unary_union([p.buffer(o.width / 2) for o, p in drawings if o.width >= CUTTER])
    for g in getattr(wide, "geoms", [wide]):
        if not g.is_empty and clear(g):
            look.append(f"stroke as wide as a cutter, clear of every track, not cut: {where(g)}")
    for f in (polygonize(unary_union([p for _, p in drawings])) if drawings else []):
        s = _sides(f)
        if s and s[0] >= 5 * s[1] >= 5 * CUTTER and clear(f) and not any(f.equals(c) for c in cuts):
            look.append(f"rectangle {s[0] / MIL:.0f} x {s[1] / MIL:.0f} mil, clear of every track, not cut: {where(f)}")
    return [list(c.exterior.coords)[:-1] for c in cuts], look


def second_outlines(board: lay.Layout) -> set[int]:
    """Board outlines, by index, that draw the first one again a little off: KiCad rejects two that cross."""
    drawn = [(i, Polygon([p[:2] for p in o.points]).buffer(0)) for i, o in enumerate(board.obstacles)
             if o.kind == lay.OB_BOARD_OUTLINE and len(o.points) > 2 and not any(p[2] for p in o.points)]
    out: set[int] = set()
    for n, (i, shape) in enumerate(drawn):
        if any(j not in out and shape.intersection(first).area > 0.95 * max(shape.area, first.area)
               for j, first in drawn[:n]):
            out.add(i)
    return out
