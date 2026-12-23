"""The words on a schematic picture, as the PDF reader gives them: text, baseline start, angle, size, in mm.

RapidOCR finds and reads lines of text. A schematic packs words close: a pin
number beside a label reads as one line ("ENABLE 2"), so lines are split
where the characters leave a gap. Each word is then placed by its own ink,
with the long lines (wires, outlines) left out, since a label often stands on
its wire. Single digits by a pin are often too small for the detector; ink
left unread that is shaped like a character, and touches no line, is read
on its own.

Upright text reads at angle 0; text running up the page (rotated counter-
clockwise) at 90, found by reading the picture turned clockwise.
"""

from __future__ import annotations

import functools
import re

import numpy as np

from ..pdf.reader import Text
from ._deps import need
from .raster import Raster

MIN_SCORE = 0.6
LONE_SCORE = 0.8
SURE = 0.9              # a word read with less confidence is listed for review
CAP = 0.72              # cap height over em: the inverse of what pdf.to_kicad.Frame.size does
LINE_MM = 3.0           # a straight run at least this long is a line, not part of a character
WORD = re.compile(r"\S+")


def available() -> bool:
    """Whether the image extra is installed."""
    from importlib.util import find_spec
    return find_spec("rapidocr_onnxruntime") is not None and find_spec("cv2") is not None


@functools.cache
def _engine():
    rapidocr = need("rapidocr_onnxruntime", "rapidocr-onnxruntime")
    return rapidocr.RapidOCR()


def _recognise(crops: list[np.ndarray]) -> list[tuple[str, float]]:
    """Read each crop as one line of text, as engine(crop, use_det=False, use_cls=False) would, in batches.

    The recogniser pads every image of a batch to the widest of the batch, or to its own standard
    width if none is wider. Crops no wider than that standard go through it together, so each sees
    exactly the input it would alone; a wider crop is read by itself, as before."""
    if not crops:
        return []
    engine = _engine()
    rec = engine.text_rec
    _, img_h, img_w = rec.rec_image_shape[:3]
    standard = img_w / img_h
    images = [engine.preprocess(engine.load_img(c))[0] for c in crops]
    out: list[tuple[str, float]] = [("", 0.0)] * len(images)
    narrow = [k for k, im in enumerate(images) if im.shape[1] / im.shape[0] <= standard]
    if narrow:
        for k, res in zip(narrow, rec([images[k] for k in narrow])[0]):
            out[k] = (res[0], float(res[1]))
    for k in sorted(set(range(len(images))) - set(narrow)):
        res = rec([images[k]])[0][0]
        out[k] = (res[0], float(res[1]))
    return out


def line_mask(r: Raster) -> np.ndarray:
    """Ink that belongs to long level or upright runs: wires, pins, outlines."""
    cv2 = need("cv2", "opencv-python")
    k = max(3, int(round(LINE_MM / r.mm_per_px)))
    ink = r.ink.astype(np.uint8)
    runs = cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1, k), np.uint8)) | \
        cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((k, 1), np.uint8))
    return runs > 0


def read_text(r: Raster, unsure: list | None = None) -> tuple[list[Text], np.ndarray]:
    """Every word on the page, and a mask of the pixels that are text.

    Words read with a confidence under SURE are added to `unsure`, when given, as
    {"text", "score", "at_mm"}."""
    cv2 = need("cv2", "opencv-python")
    lines = line_mask(r)
    glyphs = r.ink & ~lines
    h, w = r.gray.shape
    words: list[tuple[str, int, tuple[int, int, int, int]]] = []   # text, angle, ink box (x0, y0, x1, y1) in px
    scores: dict[tuple, float] = {}

    for angle, img in ((0, r.gray), (90, np.ascontiguousarray(np.rot90(r.gray, k=-1)))):
        result, _ = _engine()(img, return_word_box=True)
        for item in result or []:
            box, text, score = item[0], item[1], float(item[2])
            chars = item[3] if len(item) > 3 else None
            if score < MIN_SCORE:
                continue
            for word, cbox in _split(text, box, chars):
                ob = _to_page(cbox, angle, h)
                ink = _ink_box(glyphs, ob)
                if ink is None or not any(ch.isalnum() for ch in word):
                    continue
                bw, bh = ink[2] - ink[0], ink[3] - ink[1]
                if word in ("X", "x") and lines[max(0, ink[1] - 2):ink[3] + 3, max(0, ink[0] - 2):ink[2] + 3].any():
                    continue        # the cross of a no-connect on a pin's end, which some OCR builds read as a letter
                if angle == 90 and bh < 1.5 * bw and len(word) > 1:
                    continue        # level text read sideways
                if angle == 0 and bw < bh / 1.5 and len(word) > 1:
                    continue        # upright text read sideways
                words.append((word, angle, ink))
                scores[(word, angle, ink)] = score

    words = _dedupe(words)
    words += _lone_glyphs(r, glyphs, lines, words, cv2, scores)
    if unsure is not None:
        for wd in words:
            sc = scores.get(wd, 1.0)
            if sc < SURE:
                x0, y0, x1, y1 = wd[2]
                unsure.append({"text": wd[0], "score": round(sc, 2),
                               "at_mm": [round(x0 * r.mm_per_px, 2), round(y1 * r.mm_per_px, 2)]})

    texts, boxes = [], np.zeros((h, w), bool)
    for word, angle, (x0, y0, x1, y1) in words:
        boxes[max(0, y0 - 2):y1 + 3, max(0, x0 - 2):x1 + 3] = True
        texts.append(_text(word, angle, (x0, y0, x1, y1), r.mm_per_px))
    # whole letters: a stroke a box cut short still belongs to the word
    n, labels = cv2.connectedComponents(glyphs.astype(np.uint8), connectivity=8)
    hit = np.zeros(n, bool)
    hit[np.unique(labels[boxes & glyphs])] = True
    hit[0] = False
    return texts, boxes | hit[labels]


def _split(text: str, box, chars) -> list[tuple[str, list]]:
    """A detected line as words, each with its box (four corners, as the detector gives them).

    The detector's per-character boxes say where the gaps are; without them the line is one word.
    """
    letters = [c for c in text if not c.isspace()]
    if not chars or len(chars) != len(letters):
        return [(text.strip(), box)] if text.strip() else []
    height = float(np.median([abs(c[3][1] - c[0][1]) for c in chars])) or 1.0
    groups: list[list[int]] = [[0]]
    for k in range(1, len(letters)):
        gap = min(p[0] for p in chars[k]) - max(p[0] for p in chars[k - 1])
        if gap > 0.6 * height:
            groups.append([k])
        else:
            groups[-1].append(k)
    out = []
    for g in groups:
        pts = [p for k in g for p in chars[k]]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        # the detector's own line box is taller than its character boxes: keep its height
        by = [p[1] for p in box]
        out.append(("".join(letters[k] for k in g),
                    [(min(xs), min(by)), (max(xs), min(by)), (max(xs), max(by)), (min(xs), max(by))]))
    return out


def _to_page(box, angle: int, h: int) -> tuple[int, int, int, int]:
    """A box found in the picture (turned clockwise for angle 90) as (x0, y0, x1, y1) on the page."""
    pts = [(float(p[0]), float(p[1])) for p in box]
    if angle == 90:
        pts = [(v, h - 1 - u) for u, v in pts]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return int(min(xs)), int(min(ys)), int(np.ceil(max(xs))), int(np.ceil(max(ys)))


def _ink_box(glyphs: np.ndarray, b) -> tuple[int, int, int, int] | None:
    x0, y0, x1, y1 = max(0, b[0]), max(0, b[1]), b[2] + 1, b[3] + 1
    cut = glyphs[y0:y1, x0:x1]
    ys, xs = np.nonzero(cut)
    if not len(xs):
        return None
    return x0 + int(xs.min()), y0 + int(ys.min()), x0 + int(xs.max()) + 1, y0 + int(ys.max()) + 1


def _overlap(a, b) -> float:
    ix = min(a[2], b[2]) - max(a[0], b[0])
    iy = min(a[3], b[3]) - max(a[1], b[1])
    if ix <= 0 or iy <= 0:
        return 0.0
    small = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1])) or 1
    return ix * iy / small


def _dedupe(words):
    """A word read in both passes, or twice, is kept once: the longer reading, level text first."""
    words = sorted(words, key=lambda wd: (-len(wd[0]), wd[1]))
    kept = []
    for wd in words:
        if all(_overlap(wd[2], k[2]) < 0.5 for k in kept):
            kept.append(wd)
    return kept


def _lone_glyphs(r: Raster, glyphs, lines, words, cv2, scores=None):
    """Character-sized ink nothing has read and no line touches, read one group at a time.

    First, on the picture turned clockwise, loose ink that stands as a word of two characters or more
    running up the page (a resistor's designator beside its upright body); then, upright, what is
    left, one character or more. In that order because a letter turned on its side can still read
    as a letter ("R"), which would take the place of the word it belongs to."""
    if not words:
        return []
    heights = [(b[3] - b[1]) if a == 0 else (b[2] - b[0]) for _, a, b in words]
    cap = float(np.median(heights))
    h = r.gray.shape[0]

    def turned(a):
        return np.ascontiguousarray(np.rot90(a, k=-1))

    out = []
    known = [(h - 1 - y1, x0, h - 1 - y0, x1) for _, _, (x0, y0, x1, y1) in words]
    for text, (u0, v0, u1, v1), score in _lone_in(turned(r.gray), turned(glyphs), turned(lines), known,
                                                   cap, cv2, 2):
        out.append((text, 90, _to_page([(u0, v0), (u1, v0), (u1, v1), (u0, v1)], 90, h)))
        if scores is not None:
            scores[out[-1]] = score
    for text, box, score in _lone_in(r.gray, glyphs, lines, [b for _, _, b in words + out], cap, cv2, 1):
        out.append((text, 0, box))
        if scores is not None:
            scores[out[-1]] = score
    return out


def _lone_in(gray, glyphs, lines, known, cap: float, cv2, min_chars: int) -> list:
    """Upright words of loose characters in this picture, outside the `known` word boxes: (text, box, score)."""
    covered = np.zeros_like(glyphs)
    for x0, y0, x1, y1 in known:
        covered[max(0, y0 - 2):y1 + 3, max(0, x0 - 2):x1 + 3] = True
    near_line = cv2.dilate(lines.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0
    free = (glyphs & ~covered).astype(np.uint8)
    n, labels, stats, _ = cv2.connectedComponentsWithStats(free, connectivity=8)
    boxes = []
    for k in range(1, n):
        x, y, bw, bh, area = stats[k]
        if not 0.6 * cap <= bh <= 1.6 * cap or bw > 1.2 * cap:
            continue
        if area > 0.7 * bw * bh and bw > 0.5 * bh:
            continue        # a filled dot or square
        if near_line[y:y + bh, x:x + bw][labels[y:y + bh, x:x + bw] == k].any():
            continue        # part of a symbol
        boxes.append([x, y, x + bw, y + bh])
    boxes.sort()
    groups: list[list[int]] = []
    open_: list[list[int]] = []     # words a character further right may still join
    for b in boxes:          # characters side by side on one line are one word
        # Left to right over the whole page, so the next character in this order is often on another
        # line: a character joins any word still open on its own line, not only the last one begun.
        open_ = [g for g in open_ if b[0] - g[2] < 0.6 * cap]
        g = next((g for g in open_ if abs(b[3] - g[3]) < 0.3 * cap), None)
        if g:
            g[1], g[2], g[3] = min(g[1], b[1]), max(g[2], b[2]), max(g[3], b[3])
            g[4] += 1
        else:
            groups.append(list(b) + [1])
            open_.append(groups[-1])
    groups = [g[:4] for g in groups if g[4] >= min_chars]
    found = []
    pad = max(2, int(0.4 * cap))
    crops = [gray[max(0, y0 - pad):y1 + pad, max(0, x0 - pad):x1 + pad] for x0, y0, x1, y1 in groups]
    for (x0, y0, x1, y1), (text, score) in zip(groups, _recognise(crops)):
        text = text.strip()
        if score >= LONE_SCORE and len(text) >= min_chars and all(ch.isalnum() or ch in "+-_~" for ch in text) \
                and any(ch.isalnum() for ch in text):
            found.append((text, (int(x0), int(y0), int(x1), int(y1)), score))
    return found


def _text(word: str, angle: int, b, mm: float) -> Text:
    x0, y0, x1, y1 = b
    if angle == 0:
        x, y, length, cap = x0, y1, x1 - x0, y1 - y0
    else:   # running up the page: the baseline is the right edge, read from the bottom
        x, y, length, cap = x1, y1, y1 - y0, x1 - x0
    length *= mm
    stops = [length * k / len(word) for k in range(len(word) + 1)]
    return Text(word, round(x * mm, 4), round(y * mm, 4), angle, round(cap * mm / CAP, 4), round(length, 4),
                stops=stops)
