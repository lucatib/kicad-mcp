"""Text a plotter drew as strokes, back to text.

Some CAD programs print their own line font: the page has the drawing exactly, but every letter is a handful of
short strokes. The strokes that touch make a letter, letters in a row make a word. Which letter a shape is, OCR
says; but it is asked about whole words, and all the words vote: a font draws its A the same way every time, so
one misread word is outvoted by the others. The strokes of the words leave the drawing, which stays as exact as
it was.
"""

from __future__ import annotations

import math
import re
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace

import numpy as np

from .marked import crosses
from .reader import Page, Stroke, Text

BIG, SMALL = 7.0, 0.45              # mm: no letter is taller than one, no capital lower than the other
BAR = "\x01"                        # a plain upright bar: 1 or I, as its neighbours tell
CELLS = 16                          # a letter's shape is compared on a grid this fine
CHUNK = 12                          # letters shown to OCR at a time
CAP = 0.72                          # cap height over the size of a text


@dataclass
class Glyph:
    strokes: list[int]
    box: tuple[float, float, float, float]
    slash: bool = False


@dataclass
class Word:
    glyphs: list[Glyph]
    angle: int                      # 0, 90 for text running up the page, 270 for text running down, 180 upside down
    cap: float                      # height of its capitals, mm
    base: float                     # the baseline, on the page turned level
    classes: list[int] = field(default_factory=list)       # which shape each letter is
    chars: list[str] = field(default_factory=list)         # what they are, "" where nobody knows
    said: dict[int, str] = field(default_factory=dict)     # what OCR made of the letters
    score: float = 1.0                                     # how sure OCR was, at the least


def _level(p, angle: int) -> tuple[float, float]:
    """A point with the page turned so that text at `angle` is level: (along it, down across it)."""
    return p if angle == 0 else (-p[1], p[0]) if angle == 90 else (-p[0], -p[1]) if angle == 180 else (p[1], -p[0])


def _turn(b, angle: int) -> tuple[float, float, float, float]:
    return b if angle == 0 else (-b[3], b[0], -b[1], b[2]) if angle == 90 else \
        (-b[2], -b[3], -b[0], -b[1]) if angle == 180 else (b[1], -b[2], b[3], -b[0])


def _signs(strokes: list[Stroke]) -> set[int]:
    """Strokes of circles, coils and the crosses on pins, which would pass for letters O, C and X."""
    solid = np.array([s.box for s in strokes if s.filled] or [(-9.0,) * 4])
    out = {k for k, s in enumerate(strokes) if s.closed and len(s.points) > 8 and (
        s.curved or (np.abs(solid - s.box).max(1) < 0.12).any())}          # the edge of a dot; some fonts' O is as round
    starts = defaultdict(list)
    for k, s in enumerate(strokes):
        if 5 < len(s.points) < 40 and not s.closed:
            starts[(round(s.points[0][0]), round(s.points[0][1]))].append(k)
    size = [(s.box[2] - s.box[0], s.box[3] - s.box[1]) for s in strokes]
    after, before = defaultdict(set), Counter()
    for ks in list(starts.values()):
        for k in ks:                                           # the turn that goes on where this one ends
            x, y = strokes[k].points[-1]
            for i in (-1, 0, 1):
                for j in (-1, 0, 1):
                    for o in starts.get((round(x) + i, round(y) + j), ()):
                        if o != k and math.dist(strokes[k].points[-1], strokes[o].points[0]) < 0.15 \
                                and max(abs(size[k][0] - size[o][0]), abs(size[k][1] - size[o][1])) < 0.1:
                            after[k].add(o)
                            before[o] += 1
    for k in list(after):
        run, todo = {k}, [k]
        while todo:
            more = after.get(todo.pop(), set()) - run
            run |= more
            todo += more
        if len(run) > 2:
            out |= run
    middles, ks = crosses(strokes)
    long = [s for k, s in enumerate(strokes) if k not in ks and len(s.points) < 9]
    if middles and long:
        a = np.array([p for s in long for p in s.points[:-1]])
        b = np.array([p for s in long for p in s.points[1:]])
        d = b - a
        run = (d ** 2).sum(1)
        for m in middles:
            at = np.clip(((m - a) * d).sum(1) / np.maximum(run, 1e-9), 0, 1)
            if (np.hypot(*(a + d * at[:, None] - m).T) < 0.06).any():
                out |= {k for k in ks if math.dist(m, ((strokes[k].box[0] + strokes[k].box[2]) / 2,
                                                       (strokes[k].box[1] + strokes[k].box[3]) / 2)) < 0.1}
    return out


def _pairs(strokes: list[Stroke], signs: set[int]) -> list[tuple[int, int]]:
    """Strokes no longer than a letter that touch one another, two by two."""
    segs = [(k, p, q) for k, s in enumerate(strokes) if not s.filled and k not in signs and _long(s) < BIG
            for p, q in zip(s.points, s.points[1:])]
    cell = 0.5
    grid = defaultdict(list)
    for n, (k, p, q) in enumerate(segs):
        for i in range(int(min(p[0], q[0]) / cell - 0.1), int(max(p[0], q[0]) / cell + 0.1) + 1):
            for j in range(int(min(p[1], q[1]) / cell - 0.1), int(max(p[1], q[1]) / cell + 0.1) + 1):
                grid[(i, j)].append(n)
    out: set[tuple[int, int]] = set()
    for here in grid.values():
        for a, n in enumerate(here):
            k, p, q = segs[n]
            for m in here[a + 1:]:
                o, u, v = segs[m]
                pair = (k, o) if k < o else (o, k)
                if k != o and pair not in out and strokes[k].color == strokes[o].color and _touch(p, q, u, v, 0.03):
                    out.add(pair)
    return sorted(out)


def _long(s: Stroke) -> float:
    x0, y0, x1, y1 = s.box
    return max(x1 - x0, y1 - y0)


def _leans(s: Stroke) -> bool:
    """A slash: one slanted line."""
    if len(s.points) != 2:
        return False
    (a, b), (c, d) = s.points
    return min(abs(a - c), abs(b - d)) > 0.25 * max(abs(a - c), abs(b - d))


def _letters(strokes: list[Stroke], limit: float, signs: set[int], pairs=None) -> list[Glyph]:
    """Groups of strokes shorter than `limit` that touch one another."""
    small = [k for k, s in enumerate(strokes) if k not in signs and not s.filled
             and _long(s) < limit * (1.5 if _leans(s) else 1)]           # a slash is taller than the capitals
    parent = {k: k for k in small}

    def root(k):
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    for k, o in _pairs(strokes, signs) if pairs is None else pairs:
        if k in parent and o in parent:
            parent[root(k)] = root(o)
    groups = defaultdict(list)
    for k in small:
        groups[root(k)].append(k)
    out = []
    for g in groups.values():
        boxes = [strokes[k].box for k in g]
        out.append(Glyph(g, (min(b[0] for b in boxes), min(b[1] for b in boxes),
                             max(b[2] for b in boxes), max(b[3] for b in boxes))))
    # the bar of an A that falls short of its sides
    around = np.array([g.box for g in out]).reshape(-1, 4)
    for g in [g for g in out if len(g.strokes) == 1 and len(strokes[g.strokes[0]].points) == 2]:
        x0, y0, x1, y1 = g.box
        holds = np.flatnonzero((around[:, 0] < x0) & (around[:, 1] < y0) & (around[:, 2] > x1) & (around[:, 3] > y1))
        if len(holds) == 1 and x1 - x0 > 0.3 * (around[holds[0], 2] - around[holds[0], 0]) and out[holds[0]] is not g:
            out[holds[0]].strokes.extend(g.strokes)
            g.strokes = []
    # the dot of an i
    size = np.maximum(around[:, 2] - around[:, 0], around[:, 3] - around[:, 1])
    bars = [k for k in range(len(out)) if out[k].strokes and size[k] > 0.4]
    if bars:
        for g in [g for k, g in enumerate(out) if g.strokes and size[k] < 0.5]:
            x0, y0, x1, y1 = g.box
            b = around[bars]
            wide, tall = b[:, 2] - b[:, 0], b[:, 3] - b[:, 1]
            level = (tall > 4 * wide) & (np.abs(b[:, 0] + b[:, 2] - x0 - x1) < 0.16 * tall) \
                & (b[:, 1] - y1 > 0.05 * tall) & (b[:, 1] - y1 < 0.6 * tall)
            for n in np.flatnonzero(level & (max(x1 - x0, y1 - y0) < 0.3 * tall))[:1]:
                i = out[bars[n]]
                i.strokes.extend(g.strokes)
                i.box = min(i.box[0], x0), y0, max(i.box[2], x1), i.box[3]
                g.strokes = []
    # the rings of a percent sign, before and after its slash
    lines = [g for g in out if len(g.strokes) == 1 and _leans(strokes[g.strokes[0]])]
    rings = [(k, g) for k, g in enumerate(out) if lines and g.strokes and size[k] < 1.5 and sum(len(strokes[n].points) - 1 for n in g.strokes) > 3]
    for i in lines:
        x0, y0, x1, y1 = i.box
        tall = max(x1 - x0, y1 - y0)
        beside = [g for k, g in rings if g.strokes and size[k] < 0.6 * tall and g.box[0] > x0 - 0.45 * tall
                  and g.box[2] < x1 + 0.45 * tall and g.box[1] > y0 - 0.45 * tall and g.box[3] < y1 + 0.45 * tall]
        if len(beside) == 2:
            for g in beside:
                i.strokes.extend(g.strokes)
                i.box = min(i.box[0], g.box[0]), min(i.box[1], g.box[1]), max(i.box[2], g.box[2]), max(i.box[3], g.box[3])
                g.strokes = []
    for g in out:
        g.slash = len(g.strokes) == 1 and _leans(strokes[g.strokes[0]])
    return [g for g in out if g.strokes]


def _touch(p, q, u, v, eps: float) -> bool:
    def side(a, b, c):
        return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])

    if side(p, q, u) * side(p, q, v) < 0 and side(u, v, p) * side(u, v, q) < 0:
        return True
    return min(_dist(p, u, v), _dist(q, u, v), _dist(u, p, q), _dist(v, p, q)) < eps


def _dist(p, a, b) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / (dx * dx + dy * dy or 1.0)))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _rows(glyphs: list[Glyph], angle: int) -> list[Word]:
    """Letters side by side on one baseline, as tall as each other; low marks (- _ .) between them join in."""
    at = {id(g): _turn(g.box, angle) for g in glyphs}
    tall = [g for g in glyphs if not g.slash and SMALL < at[id(g)][3] - at[id(g)][1] < BIG
            and at[id(g)][2] - at[id(g)][0] < 1.15 * (at[id(g)][3] - at[id(g)][1])]
    rows: dict[tuple, list[Glyph]] = defaultdict(list)
    for g in sorted(tall, key=lambda g: at[id(g)][0]):
        b = at[id(g)]
        cap = b[3] - b[1]
        # the row it continues: same foot and height, not further than a space
        best = None
        for i in range(int(b[3] / 0.5) - 1, int(b[3] / 0.5) + 2):
            for row in rows[(i,)]:
                o = at[id(row[-1])]
                h = o[3] - o[1]
                if abs(o[3] - b[3]) < 0.12 * cap and abs(h - cap) < 0.12 * cap and -0.1 * cap < b[0] - o[2] < 2.4 * cap:
                    if best is None or o[2] > at[id(best[-1])][2]:
                        best = row
        if best is not None:
            best.append(g)
        else:
            rows[(int(b[3] / 0.5),)].append([g])
    words: list[Word] = []
    marks = [g for g in glyphs if at[id(g)][3] - at[id(g)][1] <= 0.75 * BIG]
    marks.sort(key=lambda g: at[id(g)][0])
    spots = np.array([at[id(g)] for g in marks]).reshape(-1, 4)
    slash = np.array([g.slash for g in marks], bool)
    for row in (r for rs in rows.values() for r in rs):
        first, last = at[id(row[0])], at[id(row[-1])]
        cap = sorted(at[id(g)][3] - at[id(g)][1] for g in row)[len(row) // 2]
        base = sorted(at[id(g)][3] for g in row)[len(row) // 2]
        own = {id(g) for g in row}
        fits = (base - np.where(slash, 1.45, 1.25) * cap < spots[:, 1]) & (spots[:, 3] < base + 0.45 * cap) \
            & (spots[:, 2] - spots[:, 0] < 1.35 * cap) & (
                (spots[:, 3] - spots[:, 1] < 0.92 * cap)
                | (spots[:, 3] > base + 0.15 * cap) & (spots[:, 1] > base - 0.85 * cap)        # g, p, q, y
                & (spots[:, 2] - spots[:, 0] < 0.8 * cap)      # but no capital on its side
                | slash & (spots[:, 3] - spots[:, 1] < 1.8 * cap) & (spots[:, 3] - spots[:, 1] > 0.8 * cap)
                # or a W, too wide to start a row: on its side it is no W
                | (spots[:, 2] - spots[:, 0] > 1.1 * cap) & (np.abs(spots[:, 3] - base) < 0.12 * cap))
        near = [marks[k] for k in np.flatnonzero(fits) if id(marks[k]) not in own]
        end = last[2]
        for m in near:                                         # each reaches out to the next: a word in small letters
            if first[0] < at[id(m)][0] < end + 1.2 * cap:
                row.append(m)
                end = max(end, at[id(m)][2])
        start = first[0]
        for m in reversed(near):
            if at[id(m)][0] <= first[0] and at[id(m)][2] > start - 1.2 * cap:
                row.append(m)
                start = min(start, at[id(m)][0])
        words.append(Word(sorted(row, key=lambda g: at[id(g)][0]), angle, cap, base))
    # small letters between two tall ones reach from one row to the next: Keyboar-d
    out: list[Word] = []
    lines = defaultdict(list)
    for w in sorted(words, key=lambda w: at[id(w.glyphs[0])][0]):
        near = [o for i in (-1, 0, 1) for o in lines[int(w.base / 0.5) + i]]
        o = next((o for o in near if abs(o.base - w.base) < 0.12 * w.cap and abs(o.cap - w.cap) < 0.12 * w.cap
                  and any(at[id(g)][3] - at[id(g)][1] < 0.85 * o.cap for g in o.glyphs[-1:] + w.glyphs[:1])
                  and at[id(w.glyphs[0])][0] - at[id(o.glyphs[-1])][2] < 0.7 * w.cap
                  and at[id(w.glyphs[-1])][2] > at[id(o.glyphs[-1])][2]), None)
        if o is None:
            out.append(w)
            lines[int(w.base / 0.5)].append(w)
        else:
            own = {id(g) for g in o.glyphs}
            o.glyphs = sorted(o.glyphs + [g for g in w.glyphs if id(g) not in own], key=lambda g: at[id(g)][0])
    return out


def _shape(strokes: list[Stroke], g: Glyph, w: Word) -> np.ndarray:
    """Points along a letter's lines, in cells of a grid as tall as a capital standing on the baseline."""
    x0 = _turn(g.box, w.angle)[0]
    out = []
    for k in g.strokes:
        uv = (np.array([_level(p, w.angle) for p in strokes[k].points]) - (x0, w.base)) * (1, -1) / w.cap * CELLS
        for p, q in zip(uv, uv[1:]):
            n = max(1, int(np.hypot(*(q - p)) * 2))
            out.append(p + (q - p) * np.linspace(0, 1, n + 1)[:, None])
    return np.unique(np.concatenate(out).round(1), axis=0)


def _alike(a: np.ndarray, b: np.ndarray) -> bool:
    """Whether every point of either shape has one of the other within a cell (one in fifty may miss)."""
    few = a[::max(1, len(a) // 16)]                            # most that differ show it at a few points
    if ((((few[:, None] - b[None]) ** 2).sum(2)).min(1) >= 1.3 ** 2).sum() > 0.02 * len(a) + 1:
        return False
    d = ((a[:, None] - b[None]) ** 2).sum(2)
    return max(np.quantile(d.min(1), 0.98), np.quantile(d.min(0), 0.98)) < 1.3 ** 2


def picture(strokes: list[Stroke], glyphs: list[Glyph], w: Word, tall: int = 34):
    """The word by itself, level, black on white, its capitals `tall` pixels high."""
    import cv2

    s = tall / w.cap
    x0 = min(_turn(g.box, w.angle)[0] for g in glyphs)
    x1 = max(_turn(g.box, w.angle)[2] for g in glyphs)
    pad = 12
    img = np.full((int(tall * 1.45) + 2 * pad, int((x1 - x0) * s) + 2 * pad, 3), 255, np.uint8)
    for g in glyphs:
        for k in g.strokes:
            pts = [(u - x0, v - w.base) for u, v in (_level(p, w.angle) for p in strokes[k].points)]
            px = np.array([[(u * s + pad) * 8, ((v + 1.1 * w.cap) * s + pad) * 8] for u, v in pts]).round().astype(np.int32)
            cv2.polylines(img, [px], False, (0, 0, 0), max(2, tall // 10), cv2.LINE_AA, 3)
    return img


def _classify(strokes: list[Stroke], words: list[Word]) -> tuple[Counter, list[np.ndarray]]:
    shapes: list[np.ndarray] = []
    bounds = np.empty((0, 4))
    seen: dict[bytes, int] = {}
    count: Counter = Counter()
    for w in words:
        for g in w.glyphs:
            s = _shape(strokes, g, w)
            key = s.tobytes()
            if key not in seen:
                own = np.concatenate([s.min(0), s.max(0)])
                near = np.flatnonzero((np.abs(bounds - own) <= 1.3).all(1))
                seen[key] = next((int(k) for k in near if _alike(shapes[k], s)), len(shapes))
                if seen[key] == len(shapes):
                    shapes.append(s)
                    bounds = np.vstack([bounds, own])
            w.classes.append(seen[key])
            count[seen[key]] += 1
    return count, shapes


SAME = {**dict.fromkeys("Il|!i", "1"), **dict.fromkeys("oQØø", "0"), "O": "0", "—": "-", "–": "-", "×": "X"}


def _slash(s: np.ndarray) -> bool:
    """Whether a stroke runs through the middle of a letter, as in a slashed zero."""
    x0, x1 = s[:, 0].min(), s[:, 0].max()
    return bool(((s[:, 0] > x0 + 0.35 * (x1 - x0)) & (s[:, 0] < x0 + 0.65 * (x1 - x0))
                 & (s[:, 1] > 0.35 * CELLS) & (s[:, 1] < 0.65 * CELLS)).any())


def _names(strokes: list[Stroke], words: list[Word], count: Counter, shapes: list[np.ndarray], read) -> dict[int, str]:
    """The character each shape is, by the vote of the words OCR read letter for letter. A letter too rare to
    have a name goes by what OCR said in its word (Word.said), if it read the rest of the word right."""
    parts = [(w, i) for w in words if len(w.glyphs) > 1 for i in range(0, len(w.glyphs), CHUNK)]
    votes: dict[int, Counter] = defaultdict(Counter)
    alike = {tuple(w.classes[i:i + CHUNK]): (w, i) for w, i in parts}        # a word that comes again is read once
    said = dict(zip(alike, read([picture(strokes, w.glyphs[i:i + CHUNK], w) for w, i in alike.values()])))
    for w, i in parts:
        text, score = said[tuple(w.classes[i:i + CHUNK])]
        text = unicodedata.normalize("NFKC", text).replace(" ", "")
        own = w.classes[i:i + CHUNK]
        w.score = min(w.score, score)
        if len(text) == len(own) and score > 0.6:
            w.said.update((i + n, ch) for n, ch in enumerate(text))
            for k, ch in zip(own, text):
                votes[k][ch] += score
    names = {}
    for k, s in enumerate(shapes):
        (x0, y0), (x1, y1) = s.min(0), s.max(0)
        wide, tall = (x1 - x0) / CELLS, (y1 - y0) / CELLS
        if tall < 0.12 and wide > 0.3:                         # a level dash says by its height which it is
            names[k] = "_" if y1 / CELLS < 0.12 else "-" if 0.25 < y0 / CELLS < 0.75 else ""
            continue
        if max(wide, tall) < 0.3:
            names[k] = "." if y0 / CELLS < 0.1 and votes[k] and count[k] > 0 else ""
            continue
        rows = np.unique(s[:, 1])
        if wide < 0.3 and tall > 0.6 and np.diff(rows).max(initial=0) > 1.5:
            names[k] = "i"
            continue
        if tall > 0.8 and 0.15 < wide < 0.9 and \
                np.abs((s[:, 0] - x0) * (y1 - y0) - (s[:, 1] - y0) * (x1 - x0)).max() < 0.04 * CELLS * np.hypot(x1 - x0, y1 - y0):
            names[k] = "/"
            continue
        full = tall > 0.85 and y0 > -0.12 * CELLS and y1 > 0.85 * CELLS       # as tall as a capital: C, not c
        groups: Counter = Counter()
        for ch, v in votes[k].items():
            ch = ch.upper() if full and ch not in "bdfhklti" else ch
            groups[SAME.get(ch, ch)] += v
        if not groups:
            continue
        (top, v), = groups.most_common(1)
        if v < 0.5 * sum(groups.values()) or v < 0.6 or v < 0.12 * count[k]:
            continue
        if top in "0123456789" and tall < 0.75 and top != "0":
            names[k] = ""                                      # beside bars taller than it: pins, with their numbers
            continue
        if top in "01":
            real: Counter = Counter()
            for ch, n in votes[k].items():
                real["Q" if ch == "Q" else "O" if top == "0" and ch in "Oo" else "I" if top == "1" and ch in "I" else top] += n
            top = real.most_common(1)[0][0]
            if top in "0O" and y1 < 0.85 * CELLS and y0 > -0.12 * CELLS:
                names[k] = "o"
                continue
            if top in "0O" and _slash(s):
                top = "0"                                      # with a stroke through it
        names[k] = top
        # a bar serves as 1 and as I in the fonts that have no other I
        if top in "1I" and x1 - x0 < 1 and any(ch in "Iil" for ch in votes[k]):
            names[k] = BAR
    return names


def _spell(chars: str) -> str:
    """The bar that is both 1 and I (written \\x01 so far), by its neighbours."""
    if re.fullmatch(r"(?=.*[OD])[0OD][4-8][0OD][235]", chars):
        return chars.replace("O", "0").replace("D", "0")       # 0402, 0603, 0805: a chip's size
    out = list(chars)
    for i, ch in enumerate(chars):
        if ch == BAR:
            before, after = chars[i - 1] if i else "", chars[i + 1:i + 3]
            inside = before.isalpha() and (not after or after[0].isalpha())
            first = not before.isalnum() and before != BAR and (
                len(after) == 2 and after.isalpha() and after not in ("UF", "NF", "PF", "KV", "UH", "NH", "MH")
                or re.match(r"C[\d\x01]", after) is not None)
            out[i] = "I" if inside and (after or len(chars) > 3) or first else "1"
    if len(out) > 4 and sum(ch.isdigit() for ch in out) == 1 and re.search(r"[A-Z]1[A-Z]{2}", "".join(out)):
        out[out.index("1")] = "I"
    if out.count(")") == out.count("(") + 1:                   # OCR takes a thin bracket for a bar
        i = next((i for i, ch in enumerate(out[:out.index(")")]) if i and ch in "1I" and chars[i] != BAR), None)
        if i is not None:
            out[i] = "("
    return "".join(out)


def spines(page: Page, sure: bool = False) -> None:
    """Some printers give every line as the outline of its ink, a long thin polygon, and often twice: back to lines."""
    thin = {}
    for k, s in enumerate(page.strokes):
        if (s.closed or s.filled) and 5 < len(s.points) < 14:
            p = np.array(s.points[:-1] if s.closed else s.points)
            c = (p.max(0) + p.min(0)) / 2
            far = p[np.hypot(*(p - c).T).argmax()] - c
            n = np.hypot(*far)
            if n < 1e-6:
                continue
            u = far / n
            along, across = (p - c) @ u, (p - c) @ (-u[1], u[0])
            wide = np.ptp(across)
            u = u if wide < 0.05 else np.linalg.svd(p - p.mean(0), full_matrices=False)[2][0]
            along, across = (p - c) @ u, (p - c) @ (-u[1], u[0])
            wide, long = np.ptp(across), np.ptp(along)
            mid = c + np.array((-u[1], u[0])) * ((across.max() + across.min()) / 2) + u * ((along.max() + along.min()) / 2)
            half = max(long - wide, 0.02) / 2
            thin[k] = Stroke([tuple((mid - u * half).tolist()), tuple((mid + u * half).tolist())], float(wide), s.color)
    if not sure and (len(thin) < 0.8 * len(page.strokes) or len(thin) < 200):
        return
    out, seen = [], set()
    for k, s in enumerate(page.strokes):
        s = thin.get(k, s)
        key = tuple(sorted((round(x, 1), round(y, 1)) for x, y in s.points)), len(s.points)
        if k not in thin or key not in seen:
            seen.add(key)
            out.append(s)
    page.strokes = out


def discs(page: Page) -> None:
    """Filled circles given as polygons of many short sides, their outline drawn over them, become filled circles."""
    round_: dict[tuple, Stroke] = {}
    rest = []
    for s in page.strokes:
        if len(s.points) > 11 and s.filled and not s.curved:
            x0, y0, x1, y1 = s.box
            cx, cy, r = (x0 + x1) / 2, (y0 + y1) / 2, (x1 - x0) / 2
            if 0.1 < r < 1.5 and all(abs(math.hypot(x - cx, y - cy) - r) < 0.12 * r + 0.03 for x, y in s.points):
                pts = list(s.points) if s.closed else [*s.points, s.points[0]]
                round_[round(cx, 1), round(cy, 1)] = replace(s, points=pts, curved=True)
                continue
        rest.append(s)
    if round_:
        def over(s):
            x0, y0, x1, y1 = s.box
            o = round_.get((round((x0 + x1) / 2, 1), round((y0 + y1) / 2, 1)))
            return o is not None and not s.filled and len(s.points) > 11 and abs((x1 - x0) - (o.box[2] - o.box[0])) < 0.1
        page.strokes = [s for s in rest if not over(s)] + list(round_.values())


def solids(page: Page) -> None:
    """Pen plots fill a dot or an arrow with lines side by side: such hatching becomes the filled shape it stands for."""
    strokes = page.strokes
    rows: dict[tuple, list] = defaultdict(list)                # level lines still to be matched, by colour and place
    for k, s in enumerate(strokes):
        if len(s.points) == 2 and not s.filled and abs(s.points[0][1] - s.points[1][1]) < 0.01:
            x0, y, x1, _ = s.box
            if 0.02 < x1 - x0 < 5:
                rows[s.color].append((y, x0, x1, k))
    boxes = np.array([s.box for s in strokes]).reshape(-1, 4)
    gone: set[int] = set()
    made = []
    for color, lines in rows.items():
        lines.sort()
        open_: list[list] = []
        shut = []
        for line in lines:
            y, x0, x1, _ = line
            shut += [h for h in open_ if y - h[-1][0] >= 0.13]
            open_ = [h for h in open_ if y - h[-1][0] < 0.13]
            mine = next((h for h in open_ if min(x1, h[-1][2]) - max(x0, h[-1][1]) > 0.5 * min(x1 - x0, h[-1][2] - h[-1][1])), None)
            if mine is None:
                open_.append([line])
            else:
                mine.append(line)
        for h in shut + open_:
            ys = sorted({round(y, 2) for y, *_ in h})
            if len(ys) < 7:
                continue
            x0, x1 = min(v[1] for v in h), max(v[2] for v in h)
            wide, tall = x1 - x0, ys[-1] - ys[0]
            e = 0.12
            own = np.flatnonzero((boxes[:, 0] > x0 - e) & (boxes[:, 1] > ys[0] - e) & (boxes[:, 2] < x1 + e) & (boxes[:, 3] < ys[-1] + e))
            own = [int(k) for k in own if strokes[k].color == color]
            box = boxes[own]
            x0, y0, x1, y1 = box[:, 0].min(), box[:, 1].min(), box[:, 2].max(), box[:, 3].max()
            side = {}
            for y, a, b, _ in h:
                lo, hi = side.get(round(y, 2), (a, b))
                side[round(y, 2)] = min(a, lo), max(b, hi)
            half = [side[y][1] - side[y][0] for y in ys]
            c, r = ((x0 + x1) / 2, (y0 + y1) / 2), max(x1 - x0, y1 - y0) / 2
            if abs(wide - tall) < 0.25 * max(wide, tall) and all(
                    abs(w / 2 - math.sqrt(max(r * r - (y - c[1]) ** 2, 0))) < 0.3 * r for y, w in zip(ys, half)):
                pts = [(c[0] + r * math.cos(a * math.pi / 8), c[1] + r * math.sin(a * math.pi / 8)) for a in range(16)]
                made.append(Stroke([*pts, pts[0]], 0.0, color, False, True, True))
            else:
                pts = [(side[y][0], y) for y in ys] + [(side[y][1], y) for y in reversed(ys)]
                pts = _corners(pts, 0.12)
                made.append(Stroke([*pts, pts[0]], 0.0, color, False, True))
            gone.update(own)
    if made:
        page.strokes = [s for k, s in enumerate(strokes) if k not in gone] + made


def outlines(page: Page) -> None:
    """The thick lines round a symbol, one by one on the page, as the closed outline they make."""
    usual = Counter(round(s.width, 2) for s in page.strokes if len(s.points) == 2).most_common(1)
    if not usual:
        return
    ends = defaultdict(list)
    dots = Counter(s.color for s in page.strokes if s.filled and s.curved and s.closed).most_common(1)
    wires = dots[0][0] if dots else None                       # symbols of another colour show by a little more width

    def key(p, w):
        return round(p[0] / 0.05), round(p[1] / 0.05), w

    def heavy(s):
        return s.width > 1.5 * max(usual[0][0], 0.05)

    def apart(s):
        return wires is not None and s.color != wires and s.width > 1.15 * max(usual[0][0], 0.05)

    page.strokes = _whole(page.strokes, apart if wires is not None else heavy)
    thick = {k: s for k, s in enumerate(page.strokes)
             if len(s.points) == 2 and (heavy(s) or apart(s)) and math.dist(*s.points) > 0.3}
    for k, s in thick.items():
        for p in s.points:
            ends[key(p, round(s.width, 2))].append(k)
    done: set[int] = set()
    made = []
    # from their free ends first: what is left then runs round
    free = [k for k, s in thick.items() if any(len(ends[key(p, round(s.width, 2))]) != 2 for p in s.points)]
    for first in [*free, *thick]:
        if first in done:
            continue
        s = thick[first]
        w, run, pts = round(s.width, 2), [first], list(s.points)
        if len(ends[key(pts[-1], w)]) != 2:
            pts.reverse()
        while len(run) < 40:
            here = ends[key(pts[-1], w)]
            if len(here) != 2:
                break
            k = here[0] if here[1] == run[-1] else here[1]
            if k in run or k in done:
                break
            a, b = thick[k].points
            run.append(k)
            pts.append(b if key(a, w) == key(pts[-1], w) else a)
        if len(run) > 2:                                       # an outline, or the bent plate of a capacitor
            shut = key(pts[-1], w) == key(pts[0], w)
            if not shut and not heavy(s):
                continue
            done.update(run)
            made.append(replace(s, points=[*pts[:-1], pts[0]] if shut else pts))
    if made:
        page.strokes = [s for k, s in enumerate(page.strokes) if k not in done] + made


def _whole(strokes: list[Stroke], which) -> list[Stroke]:
    """Straight lines drawn in two halves, as one: a half can look like a pin."""
    out = []
    rows = defaultdict(list)
    for s in strokes:
        flat = next((i for i in (0, 1) if len(s.points) == 2 and which(s) and abs(s.points[0][1 - i] - s.points[1][1 - i]) < 0.02), None)
        if flat is None:
            out.append(s)
        else:
            rows[flat, round(s.points[0][1 - flat], 1), round(s.width, 2), s.color].append(s)
    for (flat, *_), row in rows.items():
        row.sort(key=lambda s: min(p[flat] for p in s.points))
        run = None
        for s in row:
            a, b = sorted(s.points, key=lambda p: p[flat])
            if run is not None and abs(run[1][flat] - a[flat]) < 0.05 and b[flat] - run[0][flat] < 6:
                run = (run[0], b, s)
                continue
            if run is not None:
                out.append(replace(run[2], points=[run[0], run[1]]))
            run = (a, b, s)
        out.append(replace(run[2], points=[run[0], run[1]]))
    return out


def _corners(pts: list, eps: float) -> list:
    """A closed outline by its corners alone."""
    def thin(a, b):
        far, at = max(((_dist(pts[k], pts[a], pts[b % len(pts)]), k) for k in range(a + 1, b)), default=(0, 0))
        return [pts[a]] if far < eps else thin(a, at) + thin(at, b)

    m = max(range(len(pts)), key=lambda k: math.dist(pts[0], pts[k]))
    return thin(0, m) + thin(m, len(pts))


def upright(page: Page) -> None:
    """Turn a page whose words run up or down it, a landscape drawing on a portrait sheet."""
    along: Counter = Counter()
    for t in page.texts:
        along[t.angle] += len(t.text)
    turn = along.most_common(1)[0][0] if along else 0
    if turn not in (90, 270) or along[turn] < 0.6 * sum(along.values()):
        return
    w, h = page.width, page.height

    def at(p):
        return (h - p[1], p[0]) if turn == 90 else (p[1], w - p[0])

    page.width, page.height = h, w
    page.strokes = [replace(s, points=[at(p) for p in s.points]) for s in page.strokes]
    page.texts = [replace(t, x=at((t.x, t.y))[0], y=at((t.x, t.y))[1], angle=(t.angle - turn) % 360) for t in page.texts]


def is_plotted(page: Page) -> bool:
    """Whether a page has its lettering as lines: no text, or next to none for so many short lines."""
    short = sum(len(s.points) < 12 and max(s.box[2] - s.box[0], s.box[3] - s.box[1]) < 3 for s in page.strokes)
    return bool(page.strokes) and (not page.texts or short > max(500, 50 * len(page.texts)))


def is_filled(page: Page) -> bool:
    """Whether a page has its lines as thin filled shapes instead of strokes."""
    return len(page.strokes) > 100 and sum(s.filled and s.closed for s in page.strokes) > 0.9 * len(page.strokes)


def _bands(page: Page) -> None:
    """Boxes that were filled band by band, whole again; the thin ones as the lines they are."""
    out, bands = [], []
    for s in page.strokes:
        (bands if len(s.points) == 5 and s.closed and s.filled and _is_box(s) else out).append(s)
    boxes = [s.box for s in bands]
    for i in (1, 0):                                           # bands one above another, then side by side
        rows = defaultdict(list)
        for b in boxes:
            rows[round(b[1 - i], 2), round(b[3 - i], 2)].append(b)
        boxes = []
        for row in rows.values():
            row.sort(key=lambda b: b[i])
            run = list(row[0])
            for b in row[1:]:
                if b[i] < run[2 + i] + 0.01:
                    run[2 + i] = max(run[2 + i], b[2 + i])
                else:
                    boxes.append(tuple(run))
                    run = list(b)
            boxes.append(tuple(run))
    for x0, y0, x1, y1 in boxes:
        w, h = x1 - x0, y1 - y0
        if min(w, h) < 0.6 and max(w, h) > 2 * min(w, h):
            r = min(w, h) / 2
            ends = [(x0 + r, (y0 + y1) / 2), (x1 - r, (y0 + y1) / 2)] if w > h else [((x0 + x1) / 2, y0 + r), ((x0 + x1) / 2, y1 - r)]
            out.append(Stroke(ends, 2 * r, bands[0].color))
        else:
            out.append(Stroke([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], 0.0, bands[0].color, filled=True))
    page.strokes = out


def _is_box(s: Stroke) -> bool:
    return all(a[0] == b[0] or a[1] == b[1] for a, b in zip(s.points, s.points[1:]))


def as_lines(page: Page) -> None:
    """The lines of such a page, and its dots and thick outlines, as other pages have them."""
    _bands(page)
    spines(page, sure=True)
    discs(page)
    solids(page)
    outlines(page)


def read_plotted(page: Page, read, only=None) -> int:
    """Take the words drawn as strokes out of the page's strokes and add them to its texts. `read` is given
    pictures of words and returns (text, confidence) for each; with `only`, a pattern, other words are left as
    they are. Returns how many words were found."""
    spines(page)
    discs(page)
    solids(page)
    strokes = page.strokes
    signs = _signs(strokes)
    inks = {s.color for s in strokes}                          # a word is of one colour
    others = [signs | {k for k, s in enumerate(strokes) if s.color != c} for c in inks] if len(inks) < 9 else [signs]
    pairs = _pairs(strokes, signs)
    first = [w for skip in others for letters in [_letters(strokes, BIG, skip, pairs)] for angle in (0, 90, 180, 270)
             for w in _rows(letters, angle) if len(w.glyphs) > 2]
    sizes: list[float] = []
    for cap, n in Counter(round(w.cap, 1) for w in first).most_common():
        if n > 1 and all(abs(cap - o) > 0.12 * o for o in sizes):
            sizes.append(cap)
    # a letter's strokes are no longer than the letter is tall: with longer ones left out, wires do not stick to it
    words = [w for cap in sizes for skip in others for letters in [_letters(strokes, 1.25 * cap, skip, pairs)]
             for angle in (0, 90, 180, 270)
             for w in _rows(letters, angle) if abs(w.cap - cap) < 0.15 * cap]
    count, shapes = _classify(strokes, words)
    names = _names(strokes, words, count, shapes, read)

    zeros = [k for k, n in names.items() if n == "0"]
    slashed = sum(count[k] for k in zeros if _slash(shapes[k])) > max(2, 0.3 * sum(count[k] for k in zeros))

    def corner(s: np.ndarray) -> bool:
        return np.hypot(s[:, 0] - s[:, 0].min(), s[:, 1] - s[:, 1].max()).min() < 0.04 * CELLS

    fives = [k for k, n in names.items() if n == "5"]
    square = sum(count[k] for k in fives if corner(shapes[k])) > 0.2 * sum(count[k] for k in fives)
    for w in words:
        sure = [names[k] == SAME.get(w.said[i], w.said[i]) or names[k] in (w.said[i].upper(), BAR)
                for i, k in enumerate(w.classes) if names.get(k) and i in w.said]
        right = len(sure) > 1 and sum(sure) > 0.7 * len(sure)
        w.chars = [names.get(k) or (w.said.get(i, "") if right and names.get(k) is None else "") for i, k in enumerate(w.classes)]

        for i, ch in enumerate(w.chars):
            if ch == "0" and slashed and not _slash(shapes[w.classes[i]]) and any(
                    c.isalpha() for c in w.chars[max(0, i - 1):i] + w.chars[i + 1:i + 2]):
                w.chars[i] = "O"
            if ch and ch in "0O" and not slashed:              # alike in this font: by the letters beside it
                before, after = (w.chars[i - 1:i] or [""])[0], (names.get(w.classes[i + 1]) or "" if i + 1 < len(w.classes) else "")
                if any(c and c in "123456789" for c in (before, after)):
                    w.chars[i] = "0" if before.isdigit() or not before.isalpha() or before in "RCLDQUJPXY" else ch
                elif after.isalpha() and after != "O" and (before.isalpha() or i == 0 and len(w.chars) > 2):
                    w.chars[i] = "O"
            if ch and ch in "UV":                              # and U for a V with upright sides: a V has a point
                s = _shape(strokes, w.glyphs[i], w)
                foot = s[s[:, 1] < s[:, 1].min() + 0.06 * CELLS, 0]
                w.chars[i] = "V" if np.ptp(foot) < 0.3 * np.ptp(s[:, 0]) else "U"
            if ch and ch in "5S" and square:                   # OCR takes one for the other: a 5 has a corner
                w.chars[i] = "5" if corner(_shape(strokes, w.glyphs[i], w)) else "S"

    def known(w, i):
        return bool(w.chars[i])

    ends = np.array([p for k in range(len(strokes)) for p in (strokes[k].points[0], strokes[k].points[-1])]) if strokes else None
    owner = np.array([k for k in range(len(strokes)) for _ in (0, 1)])

    solid = np.array([s.box for s in strokes if s.filled] or [(-9.0,) * 4])

    def loose(g: Glyph) -> bool:
        """A figure by itself that no other line or dot ends on: a 1 or a 7, not a lead or a wire's corner."""
        for k in g.strokes:
            for p in (strokes[k].points[0], strokes[k].points[-1]):
                if ((solid[:, 0] < p[0]) & (p[0] < solid[:, 2]) & (solid[:, 1] < p[1]) & (p[1] < solid[:, 3])).any():
                    return False
                near = np.hypot(ends[:, 0] - p[0], ends[:, 1] - p[1]) < 0.06
                if any(o not in g.strokes for o in owner[near]):
                    return False
        return True

    legs = [(k, a, b) for k, s in enumerate(strokes) if not s.filled for a, b in zip(s.points, s.points[1:])
            if math.dist(a, b) > 1]

    def rests(g: Glyph) -> bool:
        """A bar standing on another line: a pin on its symbol."""
        ends_ = [p for k in g.strokes for p in (strokes[k].points[0], strokes[k].points[-1])]
        return any(_dist(p, a, b) < 0.13 for k, a, b in legs if k not in g.strokes for p in ends_)

    caps = Counter(round(w.cap, 1) for w in words if len(w.glyphs) > 2 and all(known(w, i) for i in range(len(w.glyphs))))

    def agreed(w, i, j):
        """OCR read these letters as the page's other words have them."""
        same = sum(w.said.get(k, "").upper() == w.chars[k].upper() or k in w.said and w.chars[k] in BAR + "0O5SUV"
                   for k in range(i, j))
        return w.score > 0.8 and same >= 0.9 * (j - i)

    ways: Counter = Counter()                                  # letters read for certain, by the way they stand
    for w in words:
        if len(w.glyphs) > 3 and all(w.chars) and agreed(w, 0, len(w.glyphs)):
            ways[w.angle] += len(w.glyphs)
    runs = []                                                  # (word, first, past the last) with every letter known
    for w in words:
        i = 0
        while i < len(w.glyphs):
            j = i
            while j < len(w.glyphs) and known(w, j):
                j += 1
            if j > i:
                runs.append((w, i, j))
            i = max(j, i + 1)

    def good(run):
        w, i, j = run
        text = w.chars[i:j]
        letters = sum(ch.isalnum() or ch == BAR for ch in text)
        # one way up the page is read against the other: letters under one another make words too
        share = ways[w.angle] / max([1, *ways.values()])
        return letters * (0.4 + 0.6 * share) * (0.5 + 0.5 * w.score) * (1 if agreed(w, i, j) else 0.6), j - i, share

    inner = defaultdict(set)                                   # strokes within longer runs, by the way these stand
    for w, i, j in runs:
        if j - i > 2 and agreed(w, i, j):
            inner[w.angle].update(k for g in w.glyphs[i:j] for k in g.strokes)

    def astray(w, i):
        """The last or first letter of a run, set apart from it: one of a word that crosses its line there."""
        return any(inner[a] & set(w.glyphs[i].strokes) for a in inner if (a - w.angle) % 180)

    taken: set[int] = set()
    texts = []
    for run in sorted(runs, key=good, reverse=True):
        w, i, j = run
        at = [_turn(g.box, w.angle) for g in w.glyphs]
        if j - i > 2 and at[j - 1][0] - at[j - 2][2] > 0.55 * w.cap and astray(w, j - 1):
            j -= 1
        if j - i > 2 and at[i + 1][0] - at[i][2] > 0.55 * w.cap and astray(w, i):
            i += 1
        while i < j and taken & set(w.glyphs[i].strokes):
            i += 1
        while j > i and taken & set(w.glyphs[j - 1].strokes):
            j -= 1
        while i < j and w.chars[i] in "_.":
            i += 1
        own = w.glyphs[i:j]
        chars = "".join(w.chars[i:j])
        letters = [ch for ch in chars if ch.isalnum() or ch == BAR]
        if set(chars) <= set("t") or len(own) > 2 and set(chars) in ({"I"}, {"T"}, {"H"}, {"L"}):
            continue                                           # the bars across a row of test points
        if len(own) < 4 and set(chars) <= set("IlTtLH-_" + BAR) and not all(loose(g) for g in own):
            continue                                           # a capacitor's plates and leads
        if not letters or chars == "X" or any(taken & set(g.strokes) for g in own):
            continue
        if not any(caps[round(w.cap + d, 1)] for d in (-0.1, 0, 0.1)):
            continue
        if len(own) > 2 and len(set(chars)) == 1:              # a row of ports or of plates, not a word
            at = [_turn(g.box, w.angle) for g in own]
            if max(b[0] - a[2] for a, b in zip(at, at[1:])) > 0.7 * w.cap or not all(loose(g) for g in own):
                continue
        if len(own) > 1 and sum(loose(g) for g in own) < 0.5 * len(own):
            continue
        bars = [g for g, ch in zip(own, chars) if ch in BAR + "1I"]
        if len(own) == 1 and (not loose(own[0]) or chars == BAR and rests(own[0])):
            continue
        if len(bars) == len(letters) and (len(bars) > 2 or not all(loose(g) for g in bars)):
            continue
        if only and not only.fullmatch(chars.strip()):
            continue
        taken |= {k for g in own for k in g.strokes}
        texts += _write(w, own, chars)
    page.strokes = [s for k, s in enumerate(strokes) if k not in taken]
    page.texts += texts
    page.lettered = page.lettered or bool(texts)
    outlines(page)
    upright(page)
    return len(texts)


def _write(w: Word, glyphs: list[Glyph], chars: str) -> list[Text]:
    """The word as text; far apart, its parts are texts of their own."""
    at = [_turn(g.box, w.angle)[::2] for g in glyphs]
    mid = [(a + b) / 2 for a, b in at]
    steps = sorted(b - a for a, b in zip(mid, mid[1:]))
    pitch = max(steps[len(steps) // 2], 0.7 * w.cap) if steps else w.cap
    if len(steps) < 3:
        pitch = min(pitch, 1.35 * w.cap)
    groups = [[0]]
    spaced = set()
    sheets = [m.span() for m in re.finditer(r"\[[\d\x01.,]+\]", chars)]     # [1,3]: the sheets a port's name goes on to
    for k in range(1, len(at)):
        step = mid[k] - mid[k - 1]
        beside = re.fullmatch(r"[A-Z]{1,3}\d+", chars[groups[-1][0]:k]) and re.fullmatch(r"[A-Z]{1,3}\d+", chars[k:])
        if any(k == b or k == a and step > 1.2 * pitch for a, b in sheets):
            groups.append([k])
            continue
        if step > 2.5 * pitch or step > 1.55 * w.cap and (chars.isdigit() or beside):       # numbers of pins side by side
            groups.append([k])
            continue
        if step > 1.6 * pitch:
            spaced.add(k)
        groups[-1].append(k)
    out = []
    for g in groups:
        text, stops = "", []
        for k in g:
            if k in spaced and k != g[0]:
                text += " "
                stops.append(at[k - 1][1] - at[g[0]][0])
            text += chars[k]
            stops.append(at[k][0] - at[g[0]][0])
        length = max(at[g[-1]][1] - at[g[0]][0], 0.3 * w.cap)
        text = " ".join(_spell(part) for part in text.split(" "))
        u = at[g[0]][0]
        x, y = (u, w.base) if w.angle == 0 else (w.base, -u) if w.angle == 90 else (-u, -w.base) if w.angle == 180 else (-w.base, u)
        out.append(Text(text, x, y, w.angle, w.cap / CAP, length, stops=stops + [length]))
    return out
