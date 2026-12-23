"""Bring a page whose parts were placed on a finer grid than their pins' pitch onto one grid.

Some programs let every part and group of parts sit on a grid several times finer than the pitch of the pins.
Within a part everything repeats at the pitch; from one part to the next it starts a fraction of it later, so no
single grid holds the page. Here every coordinate is moved to the grid by an amount that depends only on that
fraction: what belongs together moves together, and a wire between two groups stretches by a fraction of the pitch.
"""

from __future__ import annotations

import math
from collections import Counter, defaultdict
from dataclasses import replace

import numpy as np

from .reader import Page, Stroke

BINS = 50


def _level(s: Stroke) -> bool:
    return all(min(abs(a[0] - b[0]), abs(a[1] - b[1])) < 0.02 for a, b in zip(s.points, s.points[1:]))


def _plain(s: Stroke) -> Stroke:
    """Without points that repeat the one before."""
    kept = [q for k, q in enumerate(s.points) if not k or math.dist(q, s.points[k - 1]) > 1e-3]
    return s if len(kept) == len(s.points) or len(kept) < 2 else replace(s, points=kept)


def _touch(q, s: Stroke, near: float) -> bool:
    x0, y0, x1, y1 = s.box
    if not (x0 - near <= q[0] <= x1 + near and y0 - near <= q[1] <= y1 + near):
        return False
    for (ax, ay), (bx, by) in zip(s.points, s.points[1:]):
        n = (bx - ax) ** 2 + (by - ay) ** 2
        t = max(0.0, min(1.0, ((q[0] - ax) * (bx - ax) + (q[1] - ay) * (by - ay)) / n)) if n else 0.0
        if math.hypot(q[0] - ax - t * (bx - ax), q[1] - ay - t * (by - ay)) < near:
            return True
    return False


def _pitch(points: np.ndarray, lines: list) -> float | None:
    """The spacing of the pins: the commonest step between one parallel line and the next that start side by side."""
    rows = defaultdict(set)
    for (ax, ay), (bx, by) in lines:
        if abs(ay - by) < 0.02:
            rows["h", round(ax, 1)].add(round(ay, 2))
            rows["h", round(bx, 1)].add(round(by, 2))
        else:
            rows["v", round(ay, 1)].add(round(ax, 2))
            rows["v", round(by, 1)].add(round(bx, 2))
    steps: Counter = Counter()
    for v in rows.values():
        v = sorted(v)
        steps.update(round(b - a, 2) for a, b in zip(v, v[1:]) if 0.6 < b - a < 8)
    if sum(steps.values()) < 20:
        return None
    near = {k: sum(n for j, n in steps.items() if abs(j - k) < 0.025) for k in steps}
    first = max(near, key=lambda k: near[k])
    # the step may be two pitches (pins drawn on every other grid line): the pitch is the smallest common one it holds
    for k in sorted(near):
        if near[k] >= 0.15 * near[first] and abs(first / k - round(first / k)) < 0.03:
            first = k
            break
    # A sheet is hundreds of pitches wide: refine it until the fractions left over are as few as they get.
    tries = first * (1 + np.arange(-0.012, 0.012, 0.00002))

    def sharp(p):
        total = 0.0
        for v, n in axes:
            h = np.bincount((v / p % 1 * BINS).astype(int) % BINS, n, BINS)
            h = h + np.roll(h, 1)
            total += float((h * h).sum())
        return total

    axes = [np.unique(np.round(points[:, k], 2), return_counts=True) for k in (0, 1)]
    return float(max(tries, key=sharp))


def _cuts(v: np.ndarray, p: float) -> list[float]:
    """The fractions of the pitch where no line lies: between one placement and the next."""
    h = np.bincount((v / p % 1 * BINS).astype(int) % BINS, minlength=BINS) / len(v)
    empty = [h[k] + h[(k + 1) % BINS] + h[(k + 2) % BINS] for k in range(BINS)]
    out, k = [], 0
    while k < BINS:
        run = k
        while run < BINS and empty[run] < 0.012:
            run += 1
        if run > k:
            best = min(range(k, run), key=lambda i: (empty[i], abs(i - (k + run - 1) / 2)))
            out.append(((best + 1.5) / BINS) % 1)
        k = run + 1
    return out


def _hatched(ruled: list, p: float) -> np.ndarray:
    """Which lines run side by side with another, much closer than two pins do: the filling of a symbol."""
    a, b = (np.array([r[k] for r in ruled], float).reshape(-1, 2) for k in (0, 1))
    lo, hi = np.minimum(a, b), np.maximum(a, b)
    out = np.zeros(len(ruled), bool)
    for k in (0, 1):                                           # lines along x, lines along y
        run = np.flatnonzero(hi[:, 1 - k] - lo[:, 1 - k] < 0.02)
        if len(run):
            apart = np.abs(lo[run, 1 - k][:, None] - lo[run, 1 - k][None])
            shared = np.minimum(hi[run, k][:, None], hi[run, k][None]) - np.maximum(lo[run, k][:, None], lo[run, k][None])
            out[run] |= ((apart > 0.1) & (apart < 0.4 * p) & (shared > 0.3 * p)).any(axis=1)
    return out


def _least_joined(ruled: list, pts: np.ndarray, p: float) -> tuple[int, float, float] | None:
    """(how many lines it would join that are apart, where to cut x, where to cut y) for the best cuts."""
    cuts = _cuts(pts[:, 0], p), _cuts(pts[:, 1], p)
    if not all(cuts):
        return None
    near = 0.1 * p
    a, b = np.array([r[0] for r in ruled]), np.array([r[1] for r in ruled])

    def met(a, b, tol):
        lo, hi = np.minimum(a, b) - tol, np.maximum(a, b) + tol
        one, two = (((e[:, None] >= lo[None]) & (e[:, None] <= hi[None])).all(axis=2) for e in (a, b))
        return one | two

    before = met(a, b, near)
    reach = (before | before.T).astype(np.float32)             # joined now, directly or by way of others
    for _ in range(6):
        reach = np.minimum(reach @ reach, 1)
    apart = reach == 0
    best = None
    for cx in cuts[0]:
        for cy in cuts[1]:
            na, nb = (np.stack([np.floor(e[:, 0] / p - cx), np.floor(e[:, 1] / p - cy)], axis=1) for e in (a, b))
            wrong = int((met(na, nb, 0.01) & apart).sum())
            if best is None or wrong < best[0]:
                best = wrong, cx, cy
    return best


def realign(page: Page, grid: tuple[float, float, float]) -> tuple[Page, tuple[float, float, float]] | None:
    """The page with its parts on one grid and that grid, or None when `grid` (pitch, x0, y0) already holds it, or no grid can."""
    lines = [s for s in page.strokes if not s.closed and not s.curved and not s.filled and len(s.points) == 2 and _level(s)]
    widths = Counter(round(s.width, 2) for s in lines)
    if not widths:
        return None
    usual = widths.most_common(1)[0][0]
    ruled = [tuple(s.points) for s in lines if round(s.width, 2) == usual]
    every = np.array([q for r in ruled for q in r], float)
    first = _pitch(every, ruled)
    if first is None:
        return None
    best = None
    for p in (first, first / 2):                               # pins on every other line of the grid show it doubled
        if p < 0.6 or p < 0.4 * grid[0]:                       # so fine a grid takes in any line, a symbol's own too
            break
        kept = [r for r in ruled if math.dist(*r) > 0.9 * p]
        kept = [r for r, h in zip(kept, _hatched(kept, p)) if not h]
        pts = np.array([q for r in kept for q in r], float)
        if len(pts) < 100:
            return None
        if best is None:
            off = np.abs((pts - grid[1:]) / grid[0] - np.round((pts - grid[1:]) / grid[0]))
            if (off.max(axis=1) < 0.12).mean() > 0.8:         # one grid holds the page
                return None
        found = _least_joined(kept, pts, p)
        if found and found[0] <= 0.01 * len(kept) and (best is None or found[0] < best[0]):
            best = *found, p, pts
    if best is None or len(best) < 5:                          # it would join what is apart
        return None
    _, cx, cy, p, pts = best
    near = 0.1 * p

    def moved(q, cx, cy):
        return (math.floor(q[0] / p - cx) + 0.5) * p, (math.floor(q[1] / p - cy) + 0.5) * p

    # Lines from placement to placement stretch; the marks of a symbol move whole, with the line they touch.
    known = [np.bincount((pts[:, k] / p % 1 * BINS).astype(int) % BINS, minlength=BINS) for k in (0, 1)]
    known = [(h + np.roll(h, 1) + np.roll(h, -1)) >= max(4, 0.01 * len(pts)) for h in known]

    def usual_place(q):
        return all(known[k][int(q[k] / p % 1 * BINS) % BINS] for k in (0, 1))

    page = replace(page, strokes=[_plain(s) for s in page.strokes])
    level = [s for s in page.strokes if len(s.points) == 2 and not s.filled and _level(s)]
    filling = {id(s) for s, h in zip(level, _hatched([tuple(s.points) for s in level], p)) if h}
    straight = [s for s in page.strokes if not s.closed and not s.curved and not s.filled and _level(s) and id(s) not in filling]
    ends = Counter((round(q[0], 1), round(q[1], 1)) for s in straight for q in (s.points[0], s.points[-1]))

    def meets(q):
        return ends[round(q[0], 1), round(q[1], 1)] > 1

    long = [s for s in straight if min(math.dist(u, v) for u, v in zip(s.points, s.points[1:])) > 0.9 * p]
    def mark(s):
        """A bar of a ground symbol, a capacitor's plate: finer than the wires, and nothing at its ends."""
        if len(s.points) != 2 or any(meets(q) for q in s.points):
            return False
        return s.width < 0.8 * usual or math.dist(*s.points) < 4.3 * p and not any(
            o is not s and _touch(q, o, near) for q in s.points for o in page.strokes)

    bent = [s for s in long if not mark(s) and (
        all(usual_place(q) or meets(q) for q in s.points) or round(s.width, 2) == usual and math.dist(s.points[0], s.points[-1]) > 6 * p)]
    bent += [s for s in straight if s.width > 1.8 * usual and not any(s is o for o in bent)]
    dense = np.array([s.box for s in page.strokes if id(s) in filling], float).reshape(-1, 4)

    def in_filling(s):
        """An edge of a filled symbol: it goes with the filling."""
        x0, y0, x1, y1 = s.box
        return max(x1 - x0, y1 - y0) < 5 * p and int(((dense[:, 0] - near <= x1) & (x0 - near <= dense[:, 2]) &
                                                      (dense[:, 1] - near <= y1) & (y0 - near <= dense[:, 3])).sum()) > 3

    bent = [s for s in bent if not in_filling(s)]
    wired = {(round(q[0], 1), round(q[1], 1)) for s in bent for q in (s.points[0], s.points[-1])}
    done = {id(s) for s in bent}
    for s in straight:                                         # a small step in a wire, or a wire with one in it
        if id(s) not in done and s.width < 1.2 * usual and \
                all((round(q[0], 1), round(q[1], 1)) in wired for q in (s.points[0], s.points[-1])):
            bent.append(s)
            done.add(id(s))
    rigid = [s for s in page.strokes if id(s) not in done]
    segs = [(u, v) for s in bent for u, v in zip(s.points, s.points[1:])]
    lo = np.array([(min(u[0], v[0]), min(u[1], v[1])) for u, v in segs])
    hi = np.array([(max(u[0], v[0]), max(u[1], v[1])) for u, v in segs])

    def shift(q):
        m = moved(q, cx, cy)
        return m[0] - q[0], m[1] - q[1]

    def beside(box):
        """(distance, the segment's point nearest to the box) for the nearest wiring."""
        gap = np.hypot(np.maximum(np.maximum(lo[:, 0] - box[2], box[0] - hi[:, 0]), 0),
                       np.maximum(np.maximum(lo[:, 1] - box[3], box[1] - hi[:, 1]), 0))
        k = int(gap.argmin())
        c = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
        ends = segs[k]
        return float(gap[k]), min(ends, key=lambda e: math.dist(e, c))

    tips = np.array([q for s in bent for q in (s.points[0], s.points[-1])], float).reshape(-1, 2)

    def move(s, by):
        return replace(s, points=[(x + by[0], y + by[1]) for x, y in s.points])

    trunk = [s for s in bent if s.width > 1.8 * usual]

    def stroke_near(q, among):
        return any(x0 - s.width / 2 - near <= q[0] <= x1 + s.width / 2 + near and
                   y0 - s.width / 2 - near <= q[1] <= y1 + s.width / 2 + near for s in among for x0, y0, x1, y1 in [s.box])

    strokes, art = [], []
    for s in bent:
        strokes.append(replace(s, points=[moved(q, cx, cy) for q in s.points]))
    for s in rigid:
        x0, y0, x1, y1 = s.box
        c = (x0 + x1) / 2, (y0 + y1) / 2
        if s.filled and s.curved and max(x1 - x0, y1 - y0) < 0.9 * p and beside((*c, *c))[0] < near:
            strokes.append(move(s, shift(c)))                  # a junction dot
            continue
        if not s.closed and not s.curved and len(s.points) == 2 and not _level(s) \
                and all(usual_place(q) for q in s.points) and min(abs(s.points[0][0] - s.points[1][0]),
                                                                  abs(s.points[0][1] - s.points[1][1])) > 0.4 * p:
            on = [beside((*q, *q))[0] < near for q in s.points]
            if all(on) and any(stroke_near(q, trunk) for q in s.points):                                        # a bus entry, from the bus to a wire's end
                strokes.append(replace(s, points=[moved(q, cx, cy) for q in s.points]))
                continue
        art.append(s)
    # marks that touch are one symbol
    up = list(range(len(art)))

    def find(i):
        while up[i] != i:
            up[i] = up[up[i]]
            i = up[i]
        return i

    boxes = np.array([s.box for s in art], float).reshape(-1, 4)
    big = np.array([max(b_[2] - b_[0], b_[3] - b_[1]) > 0.3 * max(page.width, page.height) for b_ in boxes], bool)
    for i in range(len(art)):
        if big[i]:
            continue
        hit = (boxes[:, 0] - near <= boxes[i, 2]) & (boxes[i, 0] - near <= boxes[:, 2]) \
            & (boxes[:, 1] - near <= boxes[i, 3]) & (boxes[i, 1] - near <= boxes[:, 3]) & ~big
        for j in np.flatnonzero(hit[i + 1:]) + i + 1:
            up[find(i)] = find(int(j))
    groups = defaultdict(list)
    for i in range(len(art)):
        groups[find(i)].append(i)
    symbols = []                                               # (box, shift)
    for members in groups.values():
        if big[members[0]] and len(members) == 1:
            strokes.append(art[members[0]])
            continue
        box = tuple(boxes[members][:, :2].min(axis=0)) + tuple(boxes[members][:, 2:].max(axis=0))
        votes: Counter = Counter()
        for i in members:
            x0, y0, x1, y1 = boxes[i]
            for q in tips[(tips[:, 0] >= x0 - near) & (tips[:, 0] <= x1 + near) & (tips[:, 1] >= y0 - near) & (tips[:, 1] <= y1 + near)]:
                by = shift(q)
                votes[round(float(by[0]), 2), round(float(by[1]), 2)] += 1
        if votes:
            by = votes.most_common(1)[0][0]
        else:
            gap, q = beside(box)
            by = shift(q) if gap < 4 * p else (0.0, 0.0)
        symbols.append((box, by))
        # the lines that fill a mark are filling: none of them is a pin, even where one ends on the grid
        inner = np.array([art[i].box for i in members if id(art[i]) in filling], float).reshape(-1, 4)

        def fills(s):
            """A line of the filling, or a scrap of it too short to have been told by its neighbours."""
            (x0, y0, x1, y1), e = s.box, 0.1 * p
            return id(s) in filling or len(inner) > 0 and math.dist(s.points[0], s.points[-1]) < 0.3 * p and bool(
                inner[:, 0].min() - e <= x0 and inner[:, 1].min() - e <= y0
                and x1 <= inner[:, 2].max() + e and y1 <= inner[:, 3].max() + e)

        strokes += [replace(move(s, by), filled=s.filled or fills(s)) for s in (art[i] for i in members)]
    out = []
    for t in page.texts:
        gap, q = beside(t.box)
        by = shift(q) if gap < 4 * p else (0.0, 0.0)
        for box, other in symbols:
            d = math.hypot(max(box[0] - t.box[2], t.box[0] - box[2], 0), max(box[1] - t.box[3], t.box[1] - box[3], 0))
            if d < 0.7 * gap and d < 4 * p:
                gap, by = d, other
        out.append(replace(t, x=t.x + by[0], y=t.y + by[1]))
    return replace(page, strokes=strokes, texts=out), (p, p / 2, p / 2)
