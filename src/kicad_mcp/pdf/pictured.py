"""Lettering that a PDF holds as little pictures, one for each word or run of letters.

Some printer drivers paint text this way over lines that stay lines. The pictures lie exactly where the
words were: those that follow each other on one baseline are put side by side again and read by OCR.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from . import plotted
from .reader import PT, Page, Text

FEW = 20                              # pictures on a page: with fewer they are logos, not lettering
GATE = re.compile(r"[A-Z]{1,3}\d{1,3}[A-Z]?")
CAP = 0.72                            # cap height over the size of a text


@dataclass
class Piece:
    """One picture: where it stands along the direction it is read in (u) and across it (v, down), in mm."""
    angle: int
    u0: float
    u1: float
    v0: float
    v1: float
    ink: np.ndarray                   # True where there is ink


def _level(p, angle: int) -> tuple[float, float]:
    x, y = p
    return {0: (x, y), 90: (-y, x), 180: (-x, -y), 270: (y, -x)}[angle]


def _place(u: float, v: float, angle: int) -> tuple[float, float]:
    return {0: (u, v), 90: (v, -u), 180: (-u, -v), 270: (-v, u)}[angle]


def pieces(path: str | Path, number: int) -> list[Piece]:
    """The pictures small enough to be lettering on a page, numbered from 1."""
    import pypdfium2 as pdfium

    out = []
    pdf = pdfium.PdfDocument(str(path))
    try:
        page = pdf[number - 1]
        turn = page.get_rotation() % 360
        left, bottom, right, top = page.get_mediabox()

        def at(x, y):
            """A point of the page as it is shown, in mm from its top left corner."""
            x, y = x - left, y - bottom
            w, h = right - left, top - bottom
            x, y = {0: (x, h - y), 90: (y, x), 180: (w - x, y), 270: (h - y, w - x)}[turn]
            return x * PT, y * PT

        for item in page.get_objects(max_depth=5):
            if item.type != pdfium.raw.FPDF_PAGEOBJ_IMAGE:
                continue
            a, b, c, d, e, f = item.get_matrix().get()
            foot, end, head = at(e, f), at(e + a, f + b), at(e + c, f + d)
            along, up = (end[0] - foot[0], end[1] - foot[1]), (head[0] - foot[0], head[1] - foot[1])
            tall = math.hypot(*up)
            if not 0.5 < tall < 12 or min(abs(along[0]), abs(along[1])) > 0.05 * max(abs(along[0]), abs(along[1])):
                continue
            angle = round(math.degrees(math.atan2(-along[1], along[0])) / 90) % 4 * 90
            grey = np.array(item.get_bitmap().to_pil().convert("L"))
            if along[0] * up[1] - along[1] * up[0] > 0:        # mirrored: its first row is the lowest
                grey = grey[::-1]
            low, high = int(grey.min()), int(grey.max())
            ink = grey < (low + high) / 2 if low < high else np.zeros(grey.shape, bool)
            (u0, v0), (u1, v1) = _level(head, angle), _level(end, angle)
            out.append(Piece(angle, u0, u1, v0, v1, ink))
    finally:
        pdf.close()
    if sum(p.ink.mean() > 0.5 for p in out) > 0.5 * len(out):  # painted through a mask: the ink is the ones
        for p in out:
            p.ink = ~p.ink
    return out


def _sideways(p: Piece, way: int) -> Piece:
    """An upright picture of letters that lie on their side, turned to be read upwards (90) or downwards (270)."""
    if way == 90:
        return Piece(90, -p.v1, -p.v0, p.u0, p.u1, np.rot90(p.ink, -1))
    return Piece(270, p.v0, p.v1, -p.u1, -p.u0, np.rot90(p.ink, 1))


def _lying(found: list[Piece]) -> list[bool]:
    """Which upright pictures hold letters on their side. A line's pictures are all as tall as its font, however
    long; so where a picture is as wide as some font is tall, and is not that tall, its line runs up the page."""
    tall = [p.v1 - p.v0 for p in found]
    wide = [p.u1 - p.u0 for p in found]
    longs: dict[float, set] = defaultdict(set)                 # by short side: the long sides seen with it
    for w, h in zip(wide, tall):
        if max(w, h) > 2.3 * min(w, h) and min(w, h) > 0.9:
            longs[round(min(w, h), 1)].add(round(max(w, h), 1))
    fonts: list[float] = []                                    # a digit's width comes with its font's height only
    for size, seen in sorted(longs.items(), key=lambda v: (-len(v[1]), -v[0])):
        if any(all(abs(x - f) > 0.11 for f in fonts) for x in seen):
            fonts.append(size)
    across, down = defaultdict(set), defaultdict(set)          # the widths seen with a height, the heights with a width
    for w, h in zip(wide, tall):
        if all(abs(w - f) > 0.11 for f in fonts):
            across[round(h, 1)].add(round(w, 1))
        if all(abs(h - f) > 0.11 for f in fonts):
            down[round(w, 1)].add(round(h, 1))
    sizes = np.array(fonts or [0.0])

    def font(x):
        return bool((np.abs(sizes - x) < 0.08).any())

    ends = defaultdict(list)
    for k, p in enumerate(found):
        for end, at, side in (("u0", p.u0, p.v0), ("u1", p.u1, p.v0), ("v0", p.v0, p.u0), ("v1", p.v1, p.u0)):
            ends[end, round(at, 2), round(side, 1)].append(k)

    def follows(p, way):
        """Whether pictures go on where this one stops, as those of one line do, meeting to the point; and whether
        others as long do, as the rows of a list set close."""
        a, b, side = ("u0", "u1", p.v0) if way == 0 else ("v0", "v1", p.u0)
        low, high = (p.u0, p.u1) if way == 0 else (p.v0, p.v1)
        beside = [found[k] for end, at in ((b, low), (a, high)) for d in (-0.01, 0, 0.01)
                  for k in ends.get((end, round(at + d, 2), round(side, 1)), ())]
        rows = [abs((q.u1 - q.u0 if way == 0 else q.v1 - q.v0) - (high - low)) < 0.05 for q in beside]
        return not all(rows), any(rows)

    out = []
    for p, w, h in zip(found, wide, tall):
        if p.angle:
            out.append(False)
            continue
        (along, columns), (upwards, rows) = follows(p, 0), follows(p, 1)
        level, side = (along, font(h), rows, len(across[round(h, 1)])), (upwards, font(w), columns, len(down[round(w, 1)]))
        out.append(side > level)
    return out


def _lines(found: list[Piece]) -> list[list[Piece]]:
    """Pieces that continue each other on one line."""
    rows = defaultdict(list)
    for p in sorted(found, key=lambda p: p.u0):
        tall = p.v1 - p.v0
        near = [r for i in (-1, 0, 1) for r in rows[p.angle, round(p.v1 / 0.2) + i]]
        row = next((r for r in near if abs(r[-1].v1 - p.v1) < 0.05 * tall and abs(r[-1].v0 - p.v0) < 0.05 * tall
                    and -0.1 * tall < p.u0 - r[-1].u1 < 0.12 * tall
                    # as wide and a little apart: numbers side by side
                    and not (p.u0 - r[-1].u1 > 0.03 and abs((p.u1 - p.u0) - (r[-1].u1 - r[-1].u0)) < 0.03)), None)
        if row is None:
            rows[p.angle, round(p.v1 / 0.2)].append([p])
        else:
            row.append(p)
    return [r for rs in rows.values() for r in rs]


def _joined(row: list[Piece]) -> tuple[np.ndarray, float]:
    """The pieces of a line as one picture, and its pixels to the mm."""
    tall = max(p.ink.shape[0] for p in row)
    scale = tall / (row[0].v1 - row[0].v0)
    u0 = row[0].u0
    img = np.zeros((tall, max(1, math.ceil((max(p.u1 for p in row) - u0) * scale) + 1)), bool)
    for p in row:
        x = max(0, round((p.u0 - u0) * scale))
        ink = p.ink[:, :img.shape[1] - x]
        img[:ink.shape[0], x:x + ink.shape[1]] |= ink
    return img, scale


def _parts(img: np.ndarray, gap: float) -> list[tuple[int, int]]:
    """Columns from and to of the stretches of ink with no more than `gap` empty columns within."""
    used = np.flatnonzero(img.any(0))
    if not len(used):
        return []
    cuts = np.flatnonzero(np.diff(used) > gap)
    return list(zip([int(used[0]), *(int(used[k + 1]) for k in cuts)], [*(int(used[k]) + 1 for k in cuts), int(used[-1]) + 1]))


def read_pictured(page: Page, path: str | Path, read) -> int:
    """Add the words that are pictures to the page's texts and drop the white boxes behind them. `read` is
    given pictures of words and returns (text, confidence) for each. Returns how many words were found."""
    import cv2

    found = pieces(path, page.number)
    if len(found) < FEW:
        return 0
    lying = _lying(found)
    rows = [(r, *_joined(r)) for r in _lines([p for p, on in zip(found, lying) if not on])]
    # read both ways up: OCR says which it was
    for way in (90, 270):
        rows += [(r, *_joined(r)) for r in _lines([_sideways(p, way) for p, on in zip(found, lying) if on])]
    feet: Counter = Counter()                                  # where letters stand, in hundredths of a picture's height
    heads: Counter = Counter()
    for row, img, _ in rows:
        for x0, x1 in _parts(img, 0) if row[0].angle != 270 else ():
            ys = np.flatnonzero(img[:, x0:x1].any(1))
            if ys[-1] - ys[0] > 0.4 * len(img):
                feet[round((int(ys[-1]) + 1) / len(img) * 50)] += 1
                heads[round(int(ys[0]) / len(img) * 50)] += 1
    foot, head = (feet.most_common(1)[0][0] / 50, heads.most_common(1)[0][0] / 50) if feet else (0.8, 0.2)
    if not 0.35 < foot - head < 0.95:
        foot, head = 0.8, 0.2
    words, crops = [], []
    for row, img, scale in rows:
        n = len(img)
        base, cap = foot * n, (foot - head) * n
        for x0, x1 in _parts(img, 1.5 * cap):
            part = img[:, x0:x1]
            pad = max(4, round(0.25 * cap))
            big = np.pad(np.where(part, 0, 255).astype(np.uint8), pad, constant_values=255)
            if cap < 30:
                big = cv2.resize(big, None, fx=34 / cap, fy=34 / cap, interpolation=cv2.INTER_CUBIC)
            words.append((row[0], x0 / scale, (x1 - x0) / scale, base / scale, cap / scale, part))
            crops.append(np.repeat(big[:, :, None], 3, 2))
    keys = [c.shape + (c.tobytes(),) for c in crops]
    once = {k: c for k, c in zip(keys, crops)}
    said = dict(zip(once, read(list(once.values()))))
    # OCR may take SS for an 8: with fewer letters than there are marks, each mark by itself
    short = {k: _parts(c[:, :, 0] < 128, 1) for k, c in once.items() if 0 < len(said[k][0]) < 3}
    short = {k: parts for k, parts in short.items() if len(parts) in (2, 3) and len(parts) > len(said[k][0])}
    single = [np.pad(once[k][:, a:b], ((0, 0), (12, 12), (0, 0)), constant_values=255) for k, parts in short.items() for a, b in parts]
    each = iter(read(single))
    for k, parts in short.items():
        letters = [next(each) for _ in parts]
        if all(len(text) == 1 and score > 0.5 for text, score in letters):
            said[k] = "".join(text for text, _ in letters), min(score for _, score in letters)
    before = len(page.texts)
    # the way up of a word on its side: where it is unclear (a lone 0), the way of most of the others
    sure = {way: sum(said[k][1] * len(said[k][0]) for w, k in zip(words, keys) if w[0].angle == way) for way in (90, 270)}
    usual = max(sure, key=lambda way: sure[way])
    spots = defaultdict(dict)
    if any(lying):
        for w, k in zip(words, keys):
            if w[0].angle in (90, 270):
                x, y = _place(w[0].u0 + w[1] + w[2] / 2, (w[0].v0 + w[0].v1) / 2, w[0].angle)
                near = next((s for i in (0, -1, 1) for j in (0, -1, 1) if (s := (round(x * 4) + i, round(y * 4) + j)) in spots
                             and w[0].angle not in spots[s]), (round(x * 4), round(y * 4)))
                spots[near][w[0].angle] = said[k][1] * (1.5 if w[0].angle == usual else 1)
    for (first, u, length, base, cap, part), key in zip(words, keys):
        if first.angle in (90, 270) and any(lying):
            x, y = _place(first.u0 + u + length / 2, (first.v0 + first.v1) / 2, first.angle)
            both = next((spots[s] for i in (0, -1, 1) for j in (0, -1, 1) if (s := (round(x * 4) + i, round(y * 4) + j)) in spots
                         and len(spots[s]) > 1), {})
            if both and max(both, key=lambda way: both[way]) != first.angle:
                continue
        text = re.sub(r"^OR(?=\d|\s+(?:\d|D?NP))", "0R", said[key][0].strip())       # a zero ohm resistor
        if not re.search(r"[!-~]", text):
            continue
        x, y = _place(first.u0 + u, first.v0 + base, first.angle)
        page.texts.append(Text(text, x, y, first.angle, cap / CAP, length))
    size = float(np.median([t.size for t in page.texts[before:]] or [0]))
    rings = Counter(round(s.box[2] - s.box[0], 1) for s in page.strokes
                    if s.closed and len(s.points) > 12 and s.box[2] - s.box[0] > 0.7 * size > 0)
    if rings and max(rings.values()) > 10:                     # Eagle's pin layer: a ring at each pin, its kind beside it
        wide = max(rings, key=lambda k: rings[k])
        ring = [s for s in page.strokes if s.closed and len(s.points) > 12 and abs(s.box[2] - s.box[0] - wide) < 0.06]
        at = np.array([((s.box[0] + s.box[2]) / 2, (s.box[1] + s.box[3]) / 2) for s in ring])
        page.texts = page.texts[:before] + [t for t in page.texts[before:] if t.size > 0.75 * size
                                            and np.hypot(*(at - t.center).T).min() > 0.4 * wide]
        gone = {id(s) for s in ring}
        page.strokes = [s for s in page.strokes if id(s) not in gone]
    page.strokes = [s for s in page.strokes if not (s.filled and s.closed and len(s.color) and min(s.color) > 0.99)]
    plotted.read_plotted(page, read, only=GATE)                # some symbols have their designator drawn within
    page.lettered = len(page.texts) > before
    return len(page.texts) - before
