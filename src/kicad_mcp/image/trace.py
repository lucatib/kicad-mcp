"""Ink to strokes, as a CAD program would have drawn them: the PDF reader's Stroke, in mm with y down.

The recogniser wants what a vector PDF gives: level and upright lines exactly
level and upright, ends that meet where wires meet, junction dots as small
filled round shapes, everything else (symbol bodies, slanted lines, curves) as
polylines. In that order:

1. Filled blobs no line is thick enough to make (junction dots, arrowheads)
   become closed filled strokes and are taken out of the ink.
2. Level and upright runs at least 1 mm long become two-point strokes on their
   centre line. A run takes in the width of a line it meets, so its end,
   pulled in by half a line width, is that line's centre: a T or a corner
   meets exactly, and lines a junction dot joins all end at its centre, as
   CAD programs split wires at junctions. Four lines that close a rectangle
   become one closed outline, as symbol bodies are drawn.
3. The ink left is thinned to one pixel and followed into paths; at a
   crossing, paths that go straight on are joined, and so are pieces of one
   slanted line a level line cut through: a no-connect X stays two strokes.
4. Ends that stop short of a line or a dot are moved onto it.
"""

from __future__ import annotations

import math
from collections import defaultdict

import numpy as np

from ..pdf.reader import Page, Stroke
from ._deps import need
from .raster import Raster

RUN_MM = 1.0           # the shortest level or upright run taken as a line
DOT_MM = 2.5           # the largest blob taken as a dot or arrowhead
SNAP_MM = 0.3          # how far an end may stop short of what it meets
MAX_INK = 0.25         # a page more inked than this is no line drawing (a photo, noise): nothing is traced
WIRE_STEPS = 4         # grid lines longer than this many steps are cut at each step (see _grid_steps)


def page_of(r: Raster) -> Page:
    """The picture as the page the PDF reader would have given: words and strokes."""
    from .ocr import line_mask, read_text
    unsure: list[dict] = []
    texts, text_mask = read_text(r, unsure)
    ink = r.ink & ~(text_mask & ~line_mask(r))          # text out, but not the wires it stands on
    h, w = r.ink.shape
    page = Page(r.number, round(w * r.mm_per_px, 4), round(h * r.mm_per_px, 4),
                strokes(ink, r.mm_per_px), texts, images=0)
    page.ocr_unsure = unsure                            # words OCR was not sure of, for the report
    return page


def strokes(ink: np.ndarray, mm: float) -> list[Stroke]:
    cv2 = need("cv2", "opencv-python")
    ink = ink.astype(bool)
    if not ink.any() or ink.mean() > MAX_INK:
        return []
    lw = line_width(ink)
    dots, dot_mask = _dots(ink, lw, mm, cv2)
    body = ink & ~(cv2.dilate(dot_mask.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0)
    k = max(3, int(round(RUN_MM / mm)))
    u8 = body.astype(np.uint8)
    hmask = cv2.morphologyEx(u8, cv2.MORPH_OPEN, np.ones((1, k), np.uint8)) > 0
    vmask = cv2.morphologyEx(u8, cv2.MORPH_OPEN, np.ones((k, 1), np.uint8)) > 0
    level = _runs(hmask, lw, cv2, horizontal=True)
    upright = _runs(vmask, lw, cv2, horizontal=False)
    centres = [((s.box[0] + s.box[2]) / 2 / mm, (s.box[1] + s.box[3]) / 2 / mm, (s.box[2] - s.box[0]) / 2 / mm)
               for s in dots]
    level, upright = _to_dots(level, upright, centres, lw)
    level, upright = _meet(level, upright, lw)
    level = [r for r in level if r[1] - r[0] >= lw]
    upright = [r for r in upright if r[1] - r[0] >= lw]
    level, upright, boxes = _rectangles(level, upright, lw)
    level, upright = _grid_steps(level, upright, mm)

    rest = body & ~(cv2.dilate((hmask | vmask).astype(np.uint8), np.ones((3, 3), np.uint8)) > 0)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(rest.astype(np.uint8), connectivity=8)
    keep = np.zeros(n, bool)
    keep[1:] = stats[1:, cv2.CC_STAT_AREA] >= max(4, lw * lw * 2)
    rest = keep[labels]
    paths = _bridge(_paths(_thin(rest)), 4 * lw + 4)
    eps = max(1.0, 0.15 / mm)
    polylines = []
    for pts, closed in paths:
        arr = np.asarray(pts, np.float32).reshape(-1, 1, 2)
        approx = cv2.approxPolyDP(arr, eps, closed).reshape(-1, 2).tolist()
        if closed:
            approx.append(approx[0])
        if len(approx) >= 2:
            polylines.append((approx, closed))

    level, upright = _ends_at_crossings(level, upright, polylines, 2 * lw + 1)

    out: list[Stroke] = []
    for x0, x1, y, t in level:
        out.append(Stroke([(x0 * mm, y * mm), (x1 * mm, y * mm)], t * mm))
    for y0, y1, x, t in upright:
        out.append(Stroke([(x * mm, y0 * mm), (x * mm, y1 * mm)], t * mm))
    for x0, y0, x1, y1, t in boxes:
        out.append(Stroke([(x0 * mm, y0 * mm), (x1 * mm, y0 * mm), (x1 * mm, y1 * mm), (x0 * mm, y1 * mm),
                           (x0 * mm, y0 * mm)], t * mm))
    lines_px = [((x0, y), (x1, y)) for x0, x1, y, _ in level] + [((x, y0), (x, y1)) for y0, y1, x, _ in upright]
    for x0, y0, x1, y1, _ in boxes:
        lines_px += [((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x0, y1), (x1, y1)), ((x0, y0), (x0, y1))]
    near = _Near(lines_px, (SNAP_MM / mm) + lw)
    for pts, closed in polylines:
        pts = [(p[0] + 0.5, p[1] + 0.5) for p in pts]
        if not closed:
            pts[0] = _snap(pts[0], near, centres, (SNAP_MM / mm) + lw)
            pts[-1] = _snap(pts[-1], near, centres, (SNAP_MM / mm) + lw)
        out.append(Stroke([(round(x * mm, 4), round(y * mm, 4)) for x, y in pts], lw * mm, curved=_curved(pts)))
    out += dots
    return _frame(out)


def line_width(ink: np.ndarray) -> int:
    """The commonest thickness of the drawing's lines, in pixels: the commonest short run across them."""
    lengths = []
    for a in (ink, ink.T):
        padded = np.zeros((a.shape[0], a.shape[1] + 2), bool)
        padded[:, 1:-1] = a
        d = np.diff(padded.astype(np.int8), axis=1)
        starts = np.nonzero(d.ravel() == 1)[0]
        ends = np.nonzero(d.ravel() == -1)[0]
        lengths.append(ends - starts)
    counts = np.bincount(np.concatenate(lengths))
    counts = counts[:min(len(counts), 30)]
    counts[0] = 0
    return max(1, int(np.argmax(counts)))


def _dots(ink, lw, mm, cv2):
    d = int(2 * lw + 3) | 1
    disk = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (d, d))
    blobs = cv2.morphologyEx(ink.astype(np.uint8), cv2.MORPH_OPEN, disk)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(blobs, connectivity=8)
    limit = DOT_MM / mm
    out, mask = [], np.zeros(ink.shape, bool)
    for k in range(1, n):
        x, y, w, h, area = stats[k]
        if w > limit or h > limit:
            continue
        comp = labels[y:y + h, x:x + w] == k
        contours, _ = cv2.findContours(comp.astype(np.uint8), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
        c = max(contours, key=cv2.contourArea)
        perimeter = cv2.arcLength(c, True) or 1.0
        round_ = 4 * math.pi * cv2.contourArea(c) / perimeter ** 2 > 0.75
        approx = cv2.approxPolyDP(c, 0.5, True).reshape(-1, 2)
        if round_:      # a dot: a circle through its box, so that its box is square
            cx, cy, r = x + w / 2, y + h / 2, (w + h) / 4
            pts = [(cx + r * math.cos(t * math.pi / 8), cy + r * math.sin(t * math.pi / 8)) for t in range(16)]
        else:
            pts = [(x + px + 0.5, y + py + 0.5) for px, py in approx]
        pts.append(pts[0])
        out.append(Stroke([(round(px * mm, 4), round(py * mm, 4)) for px, py in pts], 0.0,
                          stroked=False, filled=True, curved=round_))
        mask[y:y + h, x:x + w] |= comp
    return out, mask


def _runs(mask, lw, cv2, horizontal: bool) -> list[tuple[float, float, float, float]]:
    """Each run as (start, end, across, thickness) in pixel-edge coordinates, ends pulled in by half a line."""
    n, labels, stats, _ = cv2.connectedComponentsWithStats(mask.astype(np.uint8), connectivity=8)
    out = []
    for k in range(1, n):
        x, y, w, h, _ = stats[k]
        if horizontal:
            comp = labels[y:y + h, x:x + w] == k
            rows = np.nonzero(comp.any(axis=1))[0]
            out.append((x + lw / 2, x + w - lw / 2, y + (rows[0] + rows[-1] + 1) / 2, len(rows)))
        else:
            comp = labels[y:y + h, x:x + w] == k
            cols = np.nonzero(comp.any(axis=0))[0]
            out.append((y + lw / 2, y + h - lw / 2, x + (cols[0] + cols[-1] + 1) / 2, len(cols)))
    return out


def _to_dots(level, upright, centres, lw):
    """Ends at a dot moved to its centre: the lines a junction dot joins all end there, as a CAD program
    draws them split at the junction."""
    def at_dot(p):
        for cx, cy, r in centres:
            if math.dist(p, (cx, cy)) <= r + 2 * lw:
                return cx, cy
        return None

    def fix(runs, horizontal):
        out = []
        for a, b, c, t in runs:
            for k, e in ((0, a), (1, b)):
                d = at_dot((e, c) if horizontal else (c, e))
                if d:
                    e = d[0] if horizontal else d[1]
                    c = d[1] if horizontal else d[0]
                    a, b = (e, b) if k == 0 else (a, e)
            out.append((a, b, c, t))
        return out

    return fix(level, True), fix(upright, False)


def _meet(level, upright, lw):
    """An end on a crossing line is moved onto that line's centre, so that corners and Ts meet exactly."""
    tol = lw + 1

    def fix(runs, others):
        by = defaultdict(list)                     # others by their line's coordinate, in list order
        for k, o in enumerate(others):
            by[int(o[2] // tol)].append(k)
        out = []
        for a, b, c, t in runs:
            ends = [a, b]
            for k in (0, 1):
                key = int(ends[k] // tol)
                near = sorted(by.get(key - 1, []) + by.get(key, []) + by.get(key + 1, []))
                for oa, ob, oc, _ in (others[j] for j in near):
                    if abs(ends[k] - oc) <= tol and oa - tol <= c <= ob + tol:
                        ends[k] = oc
                        break
            out.append((ends[0], ends[1], c, t))
        return out

    return fix(level, upright), fix(upright, level)


def _rectangles(level, upright, lw):
    """Four lines that close a rectangle are one closed outline, as a symbol body is drawn."""
    tol = 2 * lw + 1
    vby = defaultdict(list)
    for k, (y0, y1, x, _) in enumerate(upright):
        vby[round(x / tol)].append(k)

    def side(x, y0, y1):
        for key in (round(x / tol) - 1, round(x / tol), round(x / tol) + 1):
            for k in vby.get(key, []):
                vy0, vy1, vx, _ = upright[k]
                if k not in used_v and abs(vx - x) <= tol and abs(vy0 - y0) <= tol and abs(vy1 - y1) <= tol:
                    return k
        return None

    hby = defaultdict(list)
    for k, (x0, x1, y, _) in enumerate(level):
        hby[(round(x0 / tol), round(x1 / tol))].append(k)
    used_h, used_v, boxes = set(), set(), []
    for ks in hby.values():
        ks = sorted(ks, key=lambda k: level[k][2])
        for i, top in enumerate(ks):
            if top in used_h:
                continue
            for bottom in ks[i + 1:]:
                if bottom in used_h:
                    continue
                x0, x1, y0, t = level[top]
                bx0, bx1, y1, _ = level[bottom]
                if abs(bx0 - x0) > tol or abs(bx1 - x1) > tol or y1 - y0 < lw:
                    continue
                left = side(x0, y0, y1)
                right = side(x1, y0, y1) if left is not None else None
                if left is None or right is None or left == right:
                    continue
                used_h |= {top, bottom}
                used_v |= {left, right}
                boxes.append((upright[left][2], y0, upright[right][2], y1, t))
                break
    return ([r for k, r in enumerate(level) if k not in used_h],
            [r for k, r in enumerate(upright) if k not in used_v], boxes)


def _grid_steps(level, upright, mm):
    """Wires on the drawing's grid cut at every grid step, as some CAD programs print them.

    A picture gives each wire as one long line, so the ends the recogniser
    measures the grid from are few, and art ends off the grid can outvote
    them. The lines that lie on a grid across and at both ends (wires and
    pins) give the grid here; each such line longer than WIRE_STEPS is cut at
    each step, which changes no connection. Shorter ones stay whole: the bars
    of supply and ground symbols are recognised as single lines.
    """
    pitch = _pitch(level, upright, mm)
    if pitch is None:
        return level, upright
    p, ox, oy = pitch

    def cut(runs, along_origin, across_origin):
        out = []
        for a, b, c, t in runs:
            on = [abs((v - o) / p - round((v - o) / p)) < 0.09 for v, o in
                  ((a, along_origin), (b, along_origin), (c, across_origin))]
            if not all(on):
                out.append((a, b, c, t))
                continue
            n0, n1 = round((a - along_origin) / p), round((b - along_origin) / p)
            if n1 - n0 <= WIRE_STEPS:
                out.append((a, b, c, t))
                continue
            edges = [a] + [along_origin + k * p for k in range(n0 + 1, n1)] + [b]
            out += [(e0, e1, c, t) for e0, e1 in zip(edges, edges[1:])]
        return out

    return cut(level, ox, oy), cut(upright, oy, ox)


def _pitch(level, upright, mm):
    """(pitch, x offset, y offset) in px of the grid the drawing's wires lie on, or None.

    A line counts for a pitch when it lies on the grid across and both its
    ends do (wires and pins); capacitor plates and ground bars lie across on
    some grid but end off it. Of the pitches nearly all the length agrees on,
    the largest is the drawing's: its halves and thirds fit as well.
    """
    if len(level) + len(upright) < 3:
        return None
    rows = [(c, a, b, b - a, 0) for a, b, c, _ in level] + [(c, a, b, b - a, 1) for a, b, c, _ in upright]
    across = np.array([r[0] for r in rows], np.float64)
    e0 = np.array([r[1] for r in rows], np.float64)
    e1 = np.array([r[2] for r in rows], np.float64)
    w = np.array([r[3] for r in rows], np.float64)
    vertical = np.array([r[4] for r in rows], bool)
    # x coordinates: upright lines across, level lines' ends; y the other way round
    xs = np.concatenate([across[vertical], e0[~vertical], e1[~vertical]])
    xw = np.concatenate([w[vertical], w[~vertical], w[~vertical]])
    ys = np.concatenate([across[~vertical], e0[vertical], e1[vertical]])
    yw = np.concatenate([w[~vertical], w[vertical], w[vertical]])
    if not len(xs) or not len(ys):
        return None
    cx, cy = float(np.median(xs)), float(np.median(ys))
    pitches = np.arange(0.4, 4.0, 0.0005) / mm
    scores, offsets = np.zeros(len(pitches)), np.zeros((len(pitches), 2))
    for k in range(0, len(pitches), 400):
        p = pitches[k:k + 400, None]
        ox = _offset(xs - cx, xw, p) + cx
        oy = _offset(ys - cy, yw, p) + cy

        o_across = np.where(vertical, ox[:, None], oy[:, None])
        o_along = np.where(vertical, oy[:, None], ox[:, None])

        def on2(v, o):
            f = (v - o) / p
            return np.abs(f - np.round(f)) < 0.09

        ok = on2(across, o_across) & on2(e0, o_along) & on2(e1, o_along)
        scores[k:k + 400] = (ok * w).sum(axis=1) / w.sum()
        offsets[k:k + 400, 0], offsets[k:k + 400, 1] = ox, oy
    best = scores.max()
    if best < 0.5:
        return None
    good = np.flatnonzero(scores >= best - 0.1)
    top = good[good >= good[-1] - 60]
    k = int(top[scores[top].argmax()])
    return float(pitches[k]), float(offsets[k, 0]), float(offsets[k, 1])


def _offset(v, w, p, bins=20):
    """Per pitch (rows of p), where most of the weight lies modulo the pitch: the peak of a histogram,
    then the mean of what is near it, so that a few marks off the grid do not pull the grid off."""
    phase = (v[None, :] / p) % 1.0
    k = len(p)
    idx = np.minimum((phase * bins).astype(np.int64), bins - 1)
    hist = np.bincount((np.arange(k)[:, None] * bins + idx).ravel(), weights=np.broadcast_to(w, idx.shape).ravel(),
                       minlength=k * bins).reshape(k, bins)
    smooth = hist + np.roll(hist, 1, axis=1) + np.roll(hist, -1, axis=1)
    peak = (smooth.argmax(axis=1) + 0.5) / bins
    d = (phase - peak[:, None] + 0.5) % 1.0 - 0.5
    near = np.abs(d) < 1.5 / bins
    shift = (d * near * w).sum(axis=1) / np.maximum((near * w).sum(axis=1), 1e-9)
    return (peak + shift) * p[:, 0]


def _bridge(paths, gap):
    """Pieces of one slanted line, cut where a level or upright line crossed it, joined again.

    Ends facing each other across at most `gap` px, in line, are paired, nearest first, each end once.
    """
    def heading(pts, at_start):
        seg = pts if at_start else pts[::-1]
        near, far = seg[min(2, len(seg) - 1)], seg[min(12, len(seg) - 1)]   # past the hook thinning leaves at a cut
        return math.atan2(near[1] - far[1], near[0] - far[0])               # pointing out of the end

    paths = [(list(p), c) for p, c in paths]
    ends = [(k, at_start, p[0] if at_start else p[-1], heading(p, at_start))
            for k, (p, closed) in enumerate(paths) if not closed and len(p) >= 3 for at_start in (True, False)]
    cells = defaultdict(list)
    for n, (_, _, q, _) in enumerate(ends):
        cells[(int(q[0] // gap), int(q[1] // gap))].append(n)
    pairs = []
    for n, (k, _, q, h) in enumerate(ends):
        cx, cy = int(q[0] // gap), int(q[1] // gap)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                for m in cells.get((cx + dx, cy + dy), ()):
                    if m <= n or ends[m][0] == k:
                        continue
                    q2, h2 = ends[m][2], ends[m][3]
                    d = math.dist(q, q2)
                    if d > gap or d < 1:
                        continue
                    towards = math.atan2(q2[1] - q[1], q2[0] - q[0])
                    opposite = abs((h - h2 + math.pi) % (2 * math.pi) - math.pi)
                    aligned = abs((h - towards + math.pi) % (2 * math.pi) - math.pi)
                    if opposite > math.radians(155) and aligned < math.radians(25):
                        pairs.append((d, n, m))
    partner: dict = {}
    for _, n, m in sorted(pairs):
        if n in partner or m in partner:
            continue
        partner[n], partner[m] = m, n
    if not partner:
        return paths
    end_of = {(k, at_start): n for n, (k, at_start, _, _) in enumerate(ends)}
    out, done = [], set()
    for k, (p, closed) in enumerate(paths):
        if k in done:
            continue
        if closed or (k, True) not in end_of:
            out.append((p, closed))
            done.add(k)
            continue
        # walk back to the first piece of the chain
        cur, at_start, seen = k, True, {k}
        while end_of[(cur, at_start)] in partner:
            nk, ns, _, _ = ends[partner[end_of[(cur, at_start)]]]
            if nk in seen:
                break
            seen.add(nk)
            cur, at_start = nk, not ns
        chain, closed_chain, visited = [], False, set()
        while True:
            visited.add(cur)
            done.add(cur)
            pts = paths[cur][0] if at_start else paths[cur][0][::-1]
            chain += pts
            n = end_of[(cur, not at_start)]
            if n not in partner:
                break
            nk, ns, _, _ = ends[partner[n]]
            if nk in visited:
                closed_chain = True
                break
            cur, at_start = nk, ns
        out.append((chain, closed_chain))
    return out


def _ends_at_crossings(level, upright, polylines, tol):
    """A line ending where two slanted strokes cross (a no-connect X on a pin) ends at the crossing:
    its run took in the X's middle and stops a little past it."""
    segs = [((a[0] + 0.5, a[1] + 0.5), (b[0] + 0.5, b[1] + 0.5)) for pts, closed in polylines if not closed
            for a, b in zip(pts, pts[1:]) if a[0] != b[0] and a[1] != b[1]]
    if len(segs) < 2:
        return level, upright
    cell = max(8.0, 4 * tol)
    cells = defaultdict(list)
    for n, (a, b) in enumerate(segs):
        for cx in range(int(min(a[0], b[0]) // cell), int(max(a[0], b[0]) // cell) + 1):
            for cy in range(int(min(a[1], b[1]) // cell), int(max(a[1], b[1]) // cell) + 1):
                cells[(cx, cy)].append(n)

    def crossing_near(x, y):
        near = sorted({n for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                       for n in cells.get((int(x // cell) + dx, int(y // cell) + dy), ())})
        for i, n in enumerate(near):
            for m in near[i + 1:]:
                q = _cross(*segs[n], *segs[m])
                if q and abs(q[0] - x) <= tol and abs(q[1] - y) <= tol:
                    return q
        return None

    def fix(runs, horizontal):
        out = []
        for a, b, c, t in runs:
            ends = [a, b]
            for k in (0, 1):
                q = crossing_near(ends[k], c) if horizontal else crossing_near(c, ends[k])
                if q:
                    ends[k] = q[0] if horizontal else q[1]
            out.append((ends[0], ends[1], c, t))
        return out

    return fix(level, True), fix(upright, False)


def _cross(p1, p2, p3, p4):
    """Where two segments cross, or None."""
    d = (p2[0] - p1[0]) * (p4[1] - p3[1]) - (p2[1] - p1[1]) * (p4[0] - p3[0])
    if abs(d) < 1e-9:
        return None
    t = ((p3[0] - p1[0]) * (p4[1] - p3[1]) - (p3[1] - p1[1]) * (p4[0] - p3[0])) / d
    u = ((p3[0] - p1[0]) * (p2[1] - p1[1]) - (p3[1] - p1[1]) * (p2[0] - p1[0])) / d
    if 0 <= t <= 1 and 0 <= u <= 1:
        return p1[0] + t * (p2[0] - p1[0]), p1[1] + t * (p2[1] - p1[1])
    return None


class _Near:
    """Segments by grid cell: those within `tol` of a point are among its cell's, in their original order."""

    def __init__(self, lines, tol):
        self.lines, self.cell = lines, max(8.0, float(tol))
        self.cells = defaultdict(list)
        for k, (a, b) in enumerate(lines):
            for cx in range(int((min(a[0], b[0]) - tol) // self.cell), int((max(a[0], b[0]) + tol) // self.cell) + 1):
                for cy in range(int((min(a[1], b[1]) - tol) // self.cell),
                                int((max(a[1], b[1]) + tol) // self.cell) + 1):
                    self.cells[(cx, cy)].append(k)

    def around(self, p):
        return [self.lines[k] for k in self.cells.get((int(p[0] // self.cell), int(p[1] // self.cell)), ())]


def _snap(p, near, centres, tol):
    best, d0 = p, tol
    for cx, cy, r in centres:
        d = math.dist(p, (cx, cy)) - r
        if d < d0:
            best, d0 = (cx, cy), d
    for a, b in near.around(p) if isinstance(near, _Near) else near:
        q = _nearest(p, a, b)
        d = math.dist(p, q)
        if d < d0:
            best, d0 = q, d
    return best


def _nearest(p, a, b):
    ax, ay = a
    dx, dy = b[0] - ax, b[1] - ay
    n = dx * dx + dy * dy
    t = 0.0 if n == 0 else max(0.0, min(1.0, ((p[0] - ax) * dx + (p[1] - ay) * dy) / n))
    return ax + t * dx, ay + t * dy


def _curved(pts) -> bool:
    """A polyline that turns a little at every vertex is a flattened curve; a zigzag turns sharply."""
    if len(pts) < 5:
        return False
    turns = []
    for p, q, r in zip(pts, pts[1:], pts[2:]):
        a1 = math.atan2(q[1] - p[1], q[0] - p[0])
        a2 = math.atan2(r[1] - q[1], r[0] - q[0])
        turns.append(abs((a2 - a1 + math.pi) % (2 * math.pi) - math.pi))
    return float(np.median(turns)) < math.radians(40)


def _frame(out: list[Stroke]) -> list[Stroke]:
    """The sheet's border, four long lines, as one closed rectangle: the recogniser knows it so."""
    if not out:
        return out
    xs = [p[0] for s in out for p in s.points]
    ys = [p[1] for s in out for p in s.points]
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    hs = [s for s in out if len(s.points) == 2 and s.points[0][1] == s.points[1][1]
          and abs(s.points[1][0] - s.points[0][0]) > 0.6 * w]
    vs = [s for s in out if len(s.points) == 2 and s.points[0][0] == s.points[1][0]
          and abs(s.points[1][1] - s.points[0][1]) > 0.6 * h]
    if len(hs) < 2 or len(vs) < 2:
        return out
    top, bottom = min(hs, key=lambda s: s.points[0][1]), max(hs, key=lambda s: s.points[0][1])
    left, right = min(vs, key=lambda s: s.points[0][0]), max(vs, key=lambda s: s.points[0][0])
    x0, x1, y0, y1 = left.points[0][0], right.points[0][0], top.points[0][1], bottom.points[0][1]
    tol = 2 * SNAP_MM
    if not all(abs(min(s.points[0][0], s.points[1][0]) - x0) < tol and abs(max(s.points[0][0], s.points[1][0]) - x1) < tol
               for s in (top, bottom)):
        return out
    rect = Stroke([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], top.width)
    return [s for s in out if s not in (top, bottom, left, right)] + [rect]


# --- thinning and paths ----------------------------------------------------------------


def _thin(mask: np.ndarray) -> np.ndarray:
    """Guo-Hall thinning: one-pixel-wide centre lines. (Zhang-Suen erases thick slanted lines whole.)"""
    # Only inked pixels can be removed, and a page is mostly paper: each step looks at the neighbours
    # of the pixels still inked (gathered before any is removed, so the step stays parallel), not at
    # the whole page.
    img = np.pad(mask.astype(bool), 1)
    ys, xs = np.nonzero(img)
    while True:
        changed = False
        for step in (0, 1):
            up, down, left, right = ys - 1, ys + 1, xs - 1, xs + 1
            p2, p3, p4 = img[up, xs], img[up, right], img[ys, right]
            p5, p6, p7 = img[down, right], img[down, xs], img[down, left]
            p8, p9 = img[ys, left], img[up, left]
            c = ((~p2 & (p3 | p4)).astype(np.uint8) + (~p4 & (p5 | p6)) + (~p6 & (p7 | p8)) + (~p8 & (p9 | p2)))
            n1 = (p9 | p2).astype(np.uint8) + (p3 | p4) + (p5 | p6) + (p7 | p8)
            n2 = (p2 | p3).astype(np.uint8) + (p4 | p5) + (p6 | p7) + (p8 | p9)
            n = np.minimum(n1, n2)
            m = ((p6 | p7 | ~p9) & p8) if step == 0 else ((p2 | p3 | ~p5) & p4)
            gone = (c == 1) & (n >= 2) & (n <= 3) & ~m
            if gone.any():
                img[ys[gone], xs[gone]] = False
                ys, xs = ys[~gone], xs[~gone]
                changed = True
        if not changed:
            return img[1:-1, 1:-1].copy()


STEPS = [(-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1)]


def _paths(skel: np.ndarray) -> list[tuple[list[tuple[int, int]], bool]]:
    """A thinned drawing as paths (x, y) between ends and crossings; paths straight through a crossing joined."""
    ys, xs = np.nonzero(skel)
    on = set(zip(xs.tolist(), ys.tolist()))
    if not on:
        return []

    def nbs(p):
        return [(p[0] + dx, p[1] + dy) for dx, dy in STEPS if (p[0] + dx, p[1] + dy) in on]

    degree = {p: len(nbs(p)) for p in on}
    nodes = {p for p, d in degree.items() if d != 2}
    # pixels of one crossing are one node
    node_of: dict = {}
    for p in nodes:
        if p in node_of:
            continue
        group, todo = [], [p]
        node_of[p] = p
        while todo:
            q = todo.pop()
            group.append(q)
            for r in nbs(q):
                if r in nodes and r not in node_of:
                    node_of[r] = p
                    todo.append(r)
    centre = defaultdict(list)
    for q, p in node_of.items():
        centre[p].append(q)
    centre = {p: (sum(q[0] for q in g) / len(g), sum(q[1] for q in g) / len(g)) for p, g in centre.items()}

    seen_edges: set = set()
    paths: list[list] = []
    for start in nodes:
        for nxt in nbs(start):
            if nxt in nodes and node_of[nxt] == node_of[start]:
                continue
            if (start, nxt) in seen_edges:
                continue
            path, prev, cur = [start], start, nxt
            seen_edges.add((start, nxt))
            while cur not in nodes:
                path.append(cur)
                step = [r for r in nbs(cur) if r != prev and (cur, r) not in seen_edges]
                if not step:
                    break
                seen_edges.add((cur, step[0]))
                seen_edges.add((step[0], cur))
                prev, cur = cur, step[0]
            path.append(cur)
            seen_edges.add((cur, prev))
            paths.append([node_of.get(path[0], path[0]), path, node_of.get(path[-1], path[-1])])
    loops = []
    visited = {q for _, path, _ in paths for q in path}
    for p in on - visited - nodes:
        if p in visited:
            continue
        loop, prev, cur = [p], None, p
        visited.add(p)
        while True:
            step = [r for r in nbs(cur) if r != prev and r not in visited]
            if not step:
                break
            prev, cur = cur, step[0]
            visited.add(cur)
            loop.append(cur)
        loops.append((loop, True))

    # join paths that go straight on through a crossing
    def heading(path, at_start):
        seg = path[:8] if at_start else path[::-1][:8]
        return math.atan2(seg[-1][1] - seg[0][1], seg[-1][0] - seg[0][0])

    by_node = defaultdict(list)
    for k, (a, path, b) in enumerate(paths):
        by_node[a].append((k, True))
        by_node[b].append((k, False))
    partner: dict = {}
    for node, ends in by_node.items():
        if len(ends) < 3:
            continue
        pairs = []
        for i in range(len(ends)):
            for j in range(i + 1, len(ends)):
                (ki, si), (kj, sj) = ends[i], ends[j]
                if ki == kj:
                    continue
                d = abs((heading(paths[ki][1], si) - heading(paths[kj][1], sj) + math.pi) % (2 * math.pi) - math.pi)
                if d > math.radians(150):
                    pairs.append((-d, ends[i], ends[j]))
        used = set()
        for _, e1, e2 in sorted(pairs):
            if e1 in used or e2 in used:
                continue
            used |= {e1, e2}
            partner[e1], partner[e2] = e2, e1
    out, done = [], set()
    for k in range(len(paths)):
        if k in done:
            continue
        # walk back to the start of the chain this path belongs to
        cur, at_start = k, True
        seen = {k}
        while (cur, at_start) in partner:
            nk, ns = partner[(cur, at_start)]
            if nk in seen:
                break
            seen.add(nk)
            cur, at_start = nk, not ns
        chain, closed = [], False
        k2, from_start = cur, at_start
        visited_chain = set()
        while True:
            visited_chain.add(k2)
            done.add(k2)
            path = paths[k2][1] if from_start else paths[k2][1][::-1]
            chain += path if not chain else path[1:]
            end = (k2, not from_start)
            if end not in partner:
                break
            nk, ns = partner[end]
            if nk in visited_chain:
                closed = True
                break
            k2, from_start = nk, ns
        out.append((chain, closed))
    return out + loops
