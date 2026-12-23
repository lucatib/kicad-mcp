"""Drawings that mark the tip of every pin: with the dot they also draw where wires join, or with a small cross.

There the drawing falls apart by itself. Cut every line at the marks, and what still hangs together is either a
wire, whose ends are all at marks, or a part with its pins. No grid has to be guessed and no colour is needed,
which such plots, all black, do not have.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from dataclasses import replace

import numpy as np

from . import recognise as rc
from .reader import Page, Stroke

P = tuple[float, float]
REACH = 0.2                         # mm: a line that ends this near the middle of a mark ends at the mark
EPS = 0.06                          # mm: ends closer than this are one point


def crosses(strokes: list[Stroke]) -> tuple[list[P], set[int]]:
    """Small x marks: two slanted strokes of one size through one middle, or one stroke that goes from the middle
    to each corner and back. Their centres, and their strokes."""
    at: dict[P, list[int]] = defaultdict(list)
    out, used = [], set()
    for k, s in enumerate(strokes):
        if len(s.points) in (8, 9) and s.box[2] - s.box[0] < 2 and not s.filled:
            c = s.points[0]
            arms = [(x - c[0], y - c[1]) for x, y in s.points[1::2]]
            if all(math.dist(c, p) < EPS for p in s.points[::2]) and all(abs(abs(x) - abs(y)) < 0.1 < abs(x) for x, y in arms) \
                    and len({(x > 0, y > 0) for x, y in arms}) == 4:
                out.append(c)
                used.add(k)
        if len(s.points) == 2 and not s.filled:
            (ax, ay), (bx, by) = s.points
            w, h = abs(ax - bx), abs(ay - by)
            if 0.2 < w < 2 and 0.2 < h < 2 and 0.7 < w / h < 1.4:
                at[(round((ax + bx) / 2, 1), round((ay + by) / 2, 1))].append(k)
    for ks in at.values():
        up = [k for k in ks if (strokes[k].points[0][0] - strokes[k].points[1][0])
              * (strokes[k].points[0][1] - strokes[k].points[1][1]) > 0]
        if up and len(up) < len(ks):
            b = strokes[up[0]].box
            out.append(((b[0] + b[2]) / 2, (b[1] + b[3]) / 2))
            used |= set(ks)
    return out, used


def dots(strokes: list[Stroke]) -> tuple[list[P], set[int]]:
    """Filled rounds of the size most of them have."""
    found = [(k, s.box) for k, s in enumerate(strokes) if s.closed and len(s.points) > 8
             and s.box[2] - s.box[0] < 2 and abs((s.box[2] - s.box[0]) - (s.box[3] - s.box[1])) < 0.05
             and (s.filled or s.curved)]
    solid = [b for k, b in found if strokes[k].filled]
    if not solid:
        return [], set()
    size = Counter(round(b[2] - b[0], 1) for b in solid).most_common(1)[0][0]
    out, used, seen = [], set(), set()
    for k, b in found:
        if abs(b[2] - b[0] - size) > 0.11:
            continue
        used.add(k)
        c = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
        if (key := (round(c[0], 1), round(c[1], 1))) not in seen:
            seen.add(key)
            out.append(c)
    return out, used


class Pieces:
    """The strokes cut at the marks, and which of them hang together."""

    def __init__(self, strokes: list[Stroke], marks: list[P]):
        self.marks = marks
        cells = defaultdict(list)
        for m, (x, y) in enumerate(marks):
            cells[(int(x // 5), int(y // 5))].append(m)

        def on(p, q):
            found = []
            for i in range(int((min(p[0], q[0]) - EPS) // 5), int((max(p[0], q[0]) + EPS) // 5) + 1):
                for j in range(int((min(p[1], q[1]) - EPS) // 5), int((max(p[1], q[1]) + EPS) // 5) + 1):
                    found += [m for m in cells[(i, j)] if dist(marks[m], p, q) < EPS
                              or min(math.dist(marks[m], p), math.dist(marks[m], q)) < REACH]
            return found

        self.segs: list[tuple[P, P, int]] = []                 # (from, to, the stroke it is of)
        self.touch: list[set[int]] = []                        # the marks at its ends
        for k, s in enumerate(strokes):
            for p, q in zip(s.points, s.points[1:]):
                if math.dist(p, q) < 1e-3:
                    continue
                cut = sorted({(round(math.dist(p, marks[m]), 4), m) for m in on(p, q)}) if not s.curved else []
                pts = [(p, None)] + [(marks[m], m) for d, m in cut] + [(q, None)]
                for (a, ma), (b, mb) in zip(pts, pts[1:]):
                    if math.dist(a, b) > EPS:
                        self.segs.append((a, b, k))
                        self.touch.append({m for m in (ma, mb) if m is not None})
        self._join(strokes)

    def _join(self, strokes) -> None:
        segs = self.segs
        parent = list(range(len(segs)))

        def root(k):
            while parent[k] != k:
                parent[k] = parent[parent[k]]
                k = parent[k]
            return k

        def square(s):
            return all(min(abs(p[0] - q[0]), abs(p[1] - q[1])) < EPS for p, q in zip(s.points, s.points[1:]))

        ends = defaultdict(set)
        for n, (_, _, k) in enumerate(segs):
            ends[k] |= self.touch[n]
        wires = {k for k, m in ends.items() if len(m) > 1 and square(strokes[k])}
        arcs = {k for k in ends if len(strokes[k].points) > 5 and k not in wires and not square(strokes[k])}

        def through(k):                                        # from mark to mark: a wire, whatever it crosses
            return segs[k][2] in wires

        def arc(k):
            return segs[k][2] in arcs

        self.tees: set[int] = set()                            # pieces that another ends on, away from its ends
        self.lands: list[tuple[int, P]] = []                   # and where
        cells = defaultdict(list)
        for n, (a, b, _) in enumerate(segs):
            for i in range(int((min(a[0], b[0]) - EPS) // 3), int((max(a[0], b[0]) + EPS) // 3) + 1):
                for j in range(int((min(a[1], b[1]) - EPS) // 3), int((max(a[1], b[1]) + EPS) // 3) + 1):
                    if dist(((i + 0.5) * 3, (j + 0.5) * 3), a, b) < 2.4:
                        cells[(i, j)].append(n)
        self.free: list[tuple[int, P]] = []                    # ends that meet nothing and are at no mark
        for n, (a, b, _) in enumerate(segs):
            for p in (a, b):
                if any(math.dist(p, self.marks[m]) < REACH for m in self.touch[n]):
                    continue
                met = False
                for o in cells[(int(p[0] // 3), int(p[1] // 3))]:
                    if o == n:
                        continue
                    u, v, _ = segs[o]
                    if dist(p, u, v) < EPS and not (through(o) and arc(n) or through(n) and arc(o)):
                        met = True
                        parent[root(n)] = root(o)
                        if min(math.dist(p, u), math.dist(p, v)) > EPS:
                            self.tees.add(o)
                            self.lands.append((o, p))
                if not met:
                    self.free.append((n, p))
        groups = defaultdict(list)
        for n in range(len(segs)):
            groups[root(n)].append(n)
        self.groups = list(groups.values())


def dist(p: P, a: P, b: P) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy or 1.0)))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def rings(strokes: list[Stroke], at: list[P], used: set[int]) -> dict[int, int]:
    """Circles drawn around a dot: supply symbols, as {stroke: mark}."""
    out = {}
    for k, s in enumerate(strokes):
        if k in used or not s.closed or len(s.points) < 9:
            continue
        x0, y0, x1, y1 = s.box
        if abs((x1 - x0) - (y1 - y0)) < 0.05 and x1 - x0 < 5:
            m = next((m for m, p in enumerate(at) if math.dist(p, ((x0 + x1) / 2, (y0 + y1) / 2)) < EPS), None)
            if m is not None:
                out[k] = m
    return out


class Levels:
    """One axis of the drawing as whole grid steps. Such plots seldom keep to one grid, so every row (or column)
    that something joins on gets a step of its own, in the order of the page and as near its place as that allows:
    two nets never fall together, which rounding to a grid would do."""

    def __init__(self, values, step: float):
        rows: list[list[float]] = []                           # [from, to]: one row drawn a hair off here and there
        for v in sorted(values):
            if rows and v - rows[-1][1] < 0.15 and v - rows[-1][0] < 0.35:
                rows[-1][1] = v
            else:
                rows.append([v, v])
        steps: list[int] = []
        for a, b in rows:
            n = round((a + b) / 2 / step)
            steps.append(max(n, steps[-1] + 1) if steps else n)
        self.at = [v for row in rows for v in row]
        self.to = [n * step for n in steps for _ in (0, 1)]

    def __call__(self, v: float) -> float:
        at, to = self.at, self.to
        k = bisect_right(at, v)
        if k == 0:
            return to[0] + v - at[0]
        if k == len(at):
            return to[-1] + v - at[-1]
        return to[k - 1] + (v - at[k - 1]) * (to[k] - to[k - 1]) / ((at[k] - at[k - 1]) or 1)


def _is_body(pieces: "Pieces", g: list[int], cap: float) -> bool:
    """Whether these pieces close a figure with pins on it. Wiring too can run in a ring: there the branches bend
    and are long, while a part's pins are short and straight."""
    cuts = defaultdict(list)                                   # where others end on a piece
    for n, p in pieces.lands:
        cuts[n].append(p)
    edges: dict[tuple, float] = {}

    def key(p):
        return round(p[0] / 0.1), round(p[1] / 0.1)

    for n in g:
        a, b, _ = pieces.segs[n]
        pts = sorted([a, b, *cuts[n]], key=lambda p: math.dist(a, p))
        for p, q in zip(pts, pts[1:]):
            if key(p) != key(q):
                edges[tuple(sorted((key(p), key(q))))] = math.dist(p, q)
    core = set(edges)
    while True:
        ends = Counter(p for e in core for p in e)
        leaf = {e for e in core if min(ends[e[0]], ends[e[1]]) == 1}
        if not leaf:
            break
        core -= leaf
    if not core:
        return False
    xs, ys = [p[0] for e in core for p in e], [p[1] for e in core for p in e]
    if max(max(xs) - min(xs), max(ys) - min(ys)) * 0.1 < 0.5 * cap:
        return False                                           # a line drawn twice
    on = {p for e in core for p in e}
    ends = Counter(p for e in edges for p in e)
    branches = [e for e in edges if e not in core and (e[0] in on or e[1] in on)]
    pins = [e for e in branches if edges[e] < 9 * cap and ends[e[0] if e[1] in on else e[1]] == 1]
    return len(pins) >= 0.6 * len(branches)


def _gap(a: tuple[P, P], b: tuple[P, P]) -> float:
    return min(dist(a[0], *b), dist(a[1], *b), dist(b[0], *a), dist(b[1], *a))


def recognise(page: Page) -> "rc.Circuit | None":
    """The circuit of a page that marks its pins; None where the marks are too few to go by."""
    strokes = page.strokes
    dot, dot_strokes = dots(strokes)
    cross, cross_strokes = crosses(strokes)
    marks = dot + cross if len(cross) > max(5, len(dot)) else dot
    if len(marks) < 6:
        return None
    ring = rings(strokes, marks, dot_strokes | cross_strokes)
    drop = dot_strokes | (cross_strokes if len(marks) > len(dot) else set())
    supplies = {}
    lines = []
    for k, s in enumerate(strokes):
        if k in ring:
            supplies.setdefault(ring[k], []).append(s)
        elif k not in drop:
            lines.append(s)
    # a supply's line stops at its circle: draw it on to the middle
    for m, own in supplies.items():
        r = (own[0].box[2] - own[0].box[0]) / 2
        for n, s in enumerate(lines):
            for end in (0, -1):
                if math.dist(s.points[end], marks[m]) < r + EPS:
                    pts = list(s.points)
                    pts[end] = marks[m]
                    lines[n] = Stroke(pts, s.width, s.color, s.stroked, s.filled, s.curved)
    caps = sorted(t.size * 0.72 for t in page.texts)
    cap = caps[len(caps) // 2] if caps else 1.0

    earth = _grounds(lines, marks, cap)
    gone = {id(s) for own in earth.values() for s in own}
    lines = [s for s in lines if id(s) not in gone]
    pieces = Pieces(lines, marks)
    segs, touch = pieces.segs, pieces.touch
    loose = Counter(n for n, _ in pieces.free)
    for g in pieces.groups:                                    # the arms of a supply's mark
        m = set().union(*(touch[n] for n in g))
        if len(g) == 1 and loose[g[0]] == 1 and m & set(supplies) and math.dist(*segs[g[0]][:2]) < 3 * cap:
            supplies[m.pop()].append(Stroke(list(segs[g[0]][:2]), lines[segs[g[0]][2]].width))
            touch[g[0]] = {-1}
    pieces.groups = [g for g in pieces.groups if touch[g[0]] != {-1}]
    wires, bodies, bare = [], [], []                           # lists of piece numbers
    for g in pieces.groups:
        at = set().union(*(touch[n] for n in g))
        loop = _is_body(pieces, g, cap) or any(lines[segs[n][2]].curved for n in g)
        free = sum(loose[n] for n in g)
        size = sum(math.dist(*segs[n][:2]) for n in g)
        if at and not loop and (not free or free == 1 and not pieces.tees & set(g) and size > 4 * cap):
            wires.append(g)
        elif at:
            bodies.append(g)
        else:
            bare.append(g)

    def spot(g):
        pts = [p for n in g for p in segs[n][:2]]
        return min(p[0] for p in pts), min(p[1] for p in pts), max(p[0] for p in pts), max(p[1] for p in pts)

    # what is drawn in pieces, such as a capacitor's two plates or the bars of a ground, comes together again
    items = [(g, spot(g), not any(touch[n] for n in g) or any(loose[n] for n in g)) for g in bodies + bare]
    items = [i for i in items if any(touch[n] for n in i[0]) or max(i[1][2] - i[1][0], i[1][3] - i[1][1]) < 12 * cap]
    parent = list(range(len(items)))

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for i, (g, b, open_) in enumerate(items):
        if not open_:
            continue
        for j, (h, c, _) in enumerate(items):
            if i == j or root(i) == root(j) or rc.box_gap(b, c) > 1.15 * cap:
                continue
            if set().union(*(touch[n] for n in g)) & set().union(*(touch[n] for n in h)):
                continue
            if min(_gap(segs[n][:2], segs[o][:2]) for n in g for o in h) < 1.15 * cap:
                parent[root(i)] = root(j)
    groups = defaultdict(list)
    for k, (g, _, _) in enumerate(items):
        groups[root(k)] += g

    step, x0, y0 = rc.find_grid(marks * max(1, 40 // len(marks)))
    off = sum(max(abs((p[i] - o) / step - round((p[i] - o) / step)) for i, o in ((0, x0), (1, y0))) > 0.12 for p in marks)
    if off > 0.25 * len(marks):                                # no grid: about KiCad's own scale
        step /= max(1, round(step / 1.27))
    fixed = marks + [p for g in wires for n in g for p in segs[n][:2]]
    lx, ly = Levels([p[0] - x0 for p in fixed], step), Levels([p[1] - y0 for p in fixed], step)

    def put(p):
        return round(lx(p[0] - x0), 4), round(ly(p[1] - y0), 4)

    as_drawn, marks = marks, [put(p) for p in marks]
    segs[:] = [(put(a), put(b), k) for a, b, k in segs]
    supplies = {m: [replace(s, points=[put(p) for p in s.points]) for s in own] for m, own in supplies.items()}
    earth = {m: [replace(s, points=[put(p) for p in s.points]) for s in own] for m, own in earth.items()}
    plain = page.texts
    texts = [replace(t, x=put((t.x, t.y))[0], y=put((t.x, t.y))[1]) for t in page.texts]
    page = replace(page, texts=texts, strokes=[replace(s, points=[put(p) for p in s.points]) for s in strokes],
                   width=put((page.width, 0))[0], height=put((0, page.height))[1])
    r = rc._Recogniser(page)
    r.g, r.x0, r.y0 = step, 0.0, 0.0
    out = r.out = rc.Circuit(page, step, origin=(0.0, 0.0), wire_color=None,
                             wires_by="none (wires told apart by the marks on the pins)")
    at = [r.snap(p) for p in marks]
    r.dots = set(at[:len(dot)])
    r.wires = [w for g in wires for n in g for w in [(r.snap(segs[n][0]), r.snap(segs[n][1]))] if w[0] != w[1]]
    r.dots |= {r.snap(put(p)) for n, p in pieces.lands if any(n in g for g in wires)}      # joined without a dot
    r.frames, r.bodies, r.art, r.wire_color = [], [], [], None
    for s in page.strokes:                                     # the drawing's frame
        if s.closed and s.box[2] - s.box[0] > 0.6 * page.width and s.box[3] - s.box[1] > 0.6 * page.height:
            r.frames.append(s.box)
    done = {n for g in wires for n in g}
    tips = []                                                  # (pin, its mark on the page, whether it lies level)
    for g in groups.values():
        pins, art = [], []
        done |= set(g)
        for n in g:
            a, b, k = segs[n]
            here = [m for m in touch[n] if min(math.dist(marks[m], a), math.dist(marks[m], b)) < 2 * EPS]
            new = [m for m in here if at[m] not in [p.at for p in pins]]
            if new:
                m = new[0]
                inner = b if math.dist(marks[m], a) < math.dist(marks[m], b) else a
                pins.append(rc.Pin(at[m], inner))
                tips.append((pins[-1], as_drawn[m], abs(a[0] - b[0]) > abs(a[1] - b[1])))
            else:
                art.append(Stroke([a, b], lines[k].width, lines[k].color))
        if not pins:
            out.graphics += art
            continue
        body = rc.Part(_outline(art) or [Stroke([p.at, p.inner]) for p in pins], pins)
        r.bodies.append(body)
    out.graphics += [Stroke([a, b], lines[k].width, lines[k].color) for n, (a, b, k) in enumerate(segs) if n not in done]
    for m, own in supplies.items():
        text = r._free(lambda t: not t.text.isdigit())
        near = min(text, key=lambda i: rc.box_dist(marks[m], r.texts[i].box), default=None)
        if near is not None and rc.box_dist(marks[m], r.texts[near].box) < 2.5 * cap:
            r.used.add(near)
            t = r.texts[near]
            out.names.append(rc.NetName(t.text, at[m], "power", t.angle, own, t))
        else:
            out.graphics += own
    for m, own in earth.items():
        out.names.append(rc.NetName("GND", at[m], "power", 0, own))
    drawn = {id(t): o for t, o in zip(texts, plain)}
    r.g = 1.6 * cap                                            # the unit the texts are measured by
    for i, t in enumerate(r.texts):                            # "P1 SOCKET_2X10": the designator and the value
        head, _, rest = t.text.partition(" ")
        if rest and _is_ref(head):
            cut = t.stops[len(head) + 1] if t.stops and len(t.stops) > len(head) + 1 else t.length * (len(head) + 1) / len(t.text)
            a = math.radians(t.angle)
            r.texts[i] = replace(t, text=head, length=cut - 0.5 * cap, stops=None)
            r.texts.append(replace(t, text=rest, x=t.x + cut * math.cos(a), y=t.y - cut * math.sin(a),
                                   length=t.length - cut, stops=None))
            for new in (r.texts[i], r.texts[-1]):
                drawn[id(new)] = new
    _numbers(r, tips, drawn, 2.8 * cap)
    r.designators()
    _stacks(r, cap)
    r.pin_texts()
    r.values()
    r.phrases = True
    r.labels()
    _as_the_pins_say(r)
    for b in r.bodies:
        for p in b.pins:
            if p.name == p.number:                             # printed at both ends of the pin
                p.name = ""
    r.g = step
    r.finish()
    return out


def _numbers(r, tips, drawn: dict, reach: float) -> None:
    """Pin numbers: these programs print each beside its pin's mark. In a close row the next pin's mark may be
    nearer, but how far above its pin's line a number stands is the same all over the page."""
    free = r._free(lambda t: t.text.isdigit() and len(t.text) < 4)
    if not tips or not free:
        return
    cost = np.full((len(tips), len(free)), np.inf)
    above = np.zeros_like(cost)
    for k, (_, at, level) in enumerate(tips):
        for c, i in enumerate(free):
            t = drawn[id(r.texts[i])]
            x0, y0, x1, y1 = t.box
            d = rc.box_dist(at, t.box) + 0.3 * math.dist(at, t.center)
            if d < reach:
                cost[k, c] = d
                above[k, c] = (y0 + y1) / 2 - at[1] if level else (x0 + x1) / 2 - at[0]
    for level in (True, False):
        rows = np.array([k for k, tip in enumerate(tips) if tip[2] == level], int)
        there = above[rows][np.isfinite(cost[rows])]
        if len(there) > 5:
            usual = max(there, key=lambda v: (np.abs(there - v) < 0.2).sum() - 0.1 * abs(v))
            cost[rows] += 2 * np.maximum(np.abs(above[rows] - usual) - 0.2, 0)
    for k, c in rc.assign(cost, skip=2 * reach):
        tips[k][0].number = r.texts[free[c]].text
        r.used.add(free[c])


def _stacks(r, cap: float) -> None:
    """A designator heads its part's other texts, one under the other: the value, then the rest. The value is
    often the longer and reaches the part, where the designator itself seems to stand by nothing."""
    def under(i):
        out, last = [], r.texts[i]
        while len(out) < 5:
            a = math.radians(last.angle)
            best = None
            for k in r._free():
                t = r.texts[k]
                if k in out or k == i or t.angle != last.angle or abs(t.size / last.size - 1) > 0.15:
                    continue
                dx, dy = t.x - last.x, t.y - last.y
                along, down = dx * math.cos(a) - dy * math.sin(a), dx * math.sin(a) + dy * math.cos(a)
                own = last.size * 0.72
                if 0.8 * own < down < 3 * own and min(abs(along), abs(along + t.length - last.length)) < own \
                        and (best is None or down < best[0]):
                    best = down, k
            if best is None or _is_ref(r.texts[best[1]].text):
                break
            out.append(best[1])
            last = r.texts[best[1]]
        return out

    refs = [i for i in r._free(lambda t: _is_ref(t.text))]
    bare = [b for b in r.bodies if b.pins and not b.ref]
    if refs and bare:
        cost = np.array([[min(rc.box_gap(b.box, r.texts[k].box) for k in [i, *under(i)]) for i in refs] for b in bare])
        for k, c in rc.assign(np.where(cost < 4 * cap, cost, np.inf), skip=8 * cap):
            bare[k].ref_at = r.texts[refs[c]]
            bare[k].ref = bare[k].ref_at.text
            r.used.add(refs[c])
    for b in r.bodies:
        if b.ref_at is None:
            continue
        beside = [k for k in r._free(lambda t: t.angle == b.ref_at.angle and abs(t.size / b.ref_at.size - 1) < 0.15)
                  if abs(r.texts[k].y - b.ref_at.y) < 0.3 * cap and 0 < r.texts[k].x - b.ref_at.end[0] < 2 * cap]
        if beside and b.ref_at.angle == 0:
            b.value, b.value_at = r.texts[beside[0]].text, r.texts[beside[0]]
            r.used.add(beside[0])
            continue
        for n, k in enumerate(under(next(i for i, t in enumerate(r.texts) if t is b.ref_at))):
            t = r.texts[k]
            r.used.add(k)
            if n == 0:
                b.value, b.value_at = t.text, t
            else:
                b.fields.append((f"Text {n + 1}", t.text, t))
        if b.value_at is None and len(b.pins) > 4:             # an IC's type at one end, its designator at the other
            x0, y0, x1, y1 = b.box
            near = [k for k in r._free(lambda t: re.search(r"[A-Z].*\d", t.text) is not None and not _is_ref(t.text))
                    if rc.box_gap(b.box, r.texts[k].box) < 2 * cap and x0 - cap < r.texts[k].center[0] < x1 + cap
                    and not y0 < r.texts[k].center[1] < y1]
            if near:
                k = min(near, key=lambda k: rc.box_gap(b.box, r.texts[k].box))
                b.value, b.value_at = r.texts[k].text, r.texts[k]
                r.used.add(k)


def _is_ref(text: str) -> bool:
    return rc.REF.fullmatch(text) is not None and re.match(r"[A-Z]+", text).group() in rc.PREFIXES | {"NTC", "PTC"}


def _as_the_pins_say(r) -> None:
    """A net's name in small print and a pin's in large are the same word: SI, not S1."""
    plain = str.maketrans("IO", "10")
    names = {}
    for b in r.bodies:
        for p in b.pins:
            names.setdefault(p.name.translate(plain), p.name)
    known = {p.name for b in r.bodies for p in b.pins}
    for n in r.out.names:
        if n.kind == "label" and n.name not in known and len(n.name) > 1:
            n.name = names.get(n.name.translate(plain), n.name)


def _outline(art: list[Stroke]) -> list[Stroke]:
    """Four level and upright lines that close a rectangle, as one."""
    lines = [(s, s.box) for s in art]
    level = [(s, b) for s, b in lines if b[3] - b[1] < EPS < b[2] - b[0]]
    upright = defaultdict(list)                                # by about where they stand
    for s, b in lines:
        if b[2] - b[0] < EPS < b[3] - b[1]:
            upright[round(b[0])].append((s, b))
    rectangles, gone = [], set()

    def sides(x, y0, y1):
        return [s for i in (-1, 0, 1) for s, b in upright[round(x) + i]
                if abs(b[0] - x) < EPS and abs(b[1] - y0) < EPS and abs(b[3] - y1) < EPS]

    for a, (x0, y0, x1, _) in level:
        for b, (u0, y1, u1, _) in level:
            if y1 <= y0 + EPS or abs(u0 - x0) > EPS or abs(u1 - x1) > EPS or gone & {id(a), id(b)}:
                continue
            left, right = sides(x0, y0, y1), sides(x1, y0, y1)
            if left and right:
                gone |= {id(s) for s in [a, b, *left, *right]}
                rectangles.append(Stroke([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], a.width, a.color))
    return rectangles + [s for s in art if id(s) not in gone]


def _grounds(lines: list[Stroke], marks: list[P], cap: float) -> dict[int, list[Stroke]]:
    """Ground symbols, as {mark: strokes}: bars across one line, each shorter than the one before, the first of
    them at the mark or on a short line from it; or a triangle with its base there."""
    bars = defaultdict(list)
    for s in lines:
        if len(s.points) == 2:
            w, h = s.box[2] - s.box[0], s.box[3] - s.box[1]
            if min(w, h) < EPS and 0.3 * cap < max(w, h) < 5 * cap:
                level = w > h
                c = ((s.box[0] + s.box[2]) / 2, (s.box[1] + s.box[3]) / 2)
                bars[level].append((c if level else (c[1], c[0]), max(w, h), s))
    out = {}
    for m, p in enumerate(marks):
        for level, found in bars.items():
            x, y = p if level else (p[1], p[0])
            row = sorted((abs(c[1] - y), c[1] > y, -n, k) for k, (c, n, s) in enumerate(found)
                         if abs(c[0] - x) < 2 * EPS and abs(c[1] - y) < 4 * cap)
            for side in (True, False):
                own = [k for d, s, _, k in row if s == side or d < EPS]
                size = [found[k][1] for k in own]
                if len(own) > 1 and all(b < a - EPS for a, b in zip(size, size[1:])) and \
                        abs(found[own[0]][0][1] - y) < 2.5 * cap:
                    out[m] = [found[k][2] for k in own]
    for s in lines:                                            # a triangle that hangs from the middle of a side
        if not (s.closed and len(s.points) == 4 and max(s.box[2] - s.box[0], s.box[3] - s.box[1]) < 5 * cap):
            continue
        middles = [((a[0] + b[0]) / 2, (a[1] + b[1]) / 2) for a, b in zip(s.points, s.points[1:])
                   if min(abs(a[0] - b[0]), abs(a[1] - b[1])) < EPS]
        m = next((m for m, p in enumerate(marks) if any(math.dist(p, q) < REACH for q in middles)), None)
        if m is not None:
            out[m] = [s] + [o for o in lines if o is not s and len(o.points) == 2
                            and all(any(math.dist(p, q) < EPS for q in s.points) for p in o.points)]
    return out
