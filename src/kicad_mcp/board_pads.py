"""Where the pads of the parts read off a board photo are.

The caller says which part is where; the pads come from KiCad's own footprint of its package, laid on
the photo and moved, turned and stretched a little until they lie on the metal seen there. A part whose
pads find no metal was read wrongly, and metal no part explains is a part not read yet: both are told.
"""
from __future__ import annotations

import re
from functools import lru_cache

from . import sexpr
from .board_photos import _cv
from .errors import ToolInputError

CELL_MM = 0.05
METAL_LEVEL = 55         # a part's body is darker, and so is a hole
SHIFT_MM = .6            # how far off the position given may be
STRETCH = (.85, .92, 1.0, 1.08, 1.16, 1.25, 1.35, 1.45)     # pads are often drawn longer than the library's
FITS = .12               # metal under the pads, less the metal round them
FRAME_MM = .2
LEFT_MM2 = .5            # metal this large that no part explains is a pad not read yet
PACKAGES = (             # what is printed in a parts list, and KiCad's footprint for it
    (r"0402", "Resistor_SMD:R_0402_1005Metric"), (r"0603", "Resistor_SMD:R_0603_1608Metric"),
    (r"0805", "Resistor_SMD:R_0805_2012Metric"), (r"1206", "Resistor_SMD:R_1206_3216Metric"),
    (r"1210", "Resistor_SMD:R_1210_3225Metric"), (r"1812", "Resistor_SMD:R_1812_4532Metric"),
    (r"2512", "Resistor_SMD:R_2512_6332Metric"),
    (r"SOT-?23(-3)?", "Package_TO_SOT_SMD:SOT-23"), (r"SOT-?23-5", "Package_TO_SOT_SMD:SOT-23-5"),
    (r"SOT-?23-6", "Package_TO_SOT_SMD:SOT-23-6"), (r"SOT-?89(-3)?", "Package_TO_SOT_SMD:SOT-89-3"),
    (r"SOT-?223", "Package_TO_SOT_SMD:SOT-223-3_TabPin2"), (r"(TO-?252|DPAK)", "Package_TO_SOT_SMD:TO-252-2"),
    (r"(TO-?263|D2PAK)", "Package_TO_SOT_SMD:TO-263-2"),
    (r"(SOIC|SOP|SO)-?8", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"),
    (r"(SOIC|SOP|SO)-?14", "Package_SO:SOIC-14_3.9x8.7mm_P1.27mm"),
    (r"(SOIC|SOP|SO)-?16", "Package_SO:SOIC-16_3.9x9.9mm_P1.27mm"),
    (r"LQFP-?32", "Package_QFP:LQFP-32_7x7mm_P0.8mm"), (r"LQFP-?48", "Package_QFP:LQFP-48_7x7mm_P0.5mm"),
    (r"LQFP-?64", "Package_QFP:LQFP-64_10x10mm_P0.5mm"), (r"LQFP-?100", "Package_QFP:LQFP-100_14x14mm_P0.5mm"),
    (r"(SMA|DO-?214AC)", "Diode_SMD:D_SMA"), (r"(SMB|DO-?214AA)", "Diode_SMD:D_SMB"),
    (r"(SMC|DO-?214AB)", "Diode_SMD:D_SMC"),
    (r"SOD-?123", "Diode_SMD:D_SOD-123"), (r"SOD-?323", "Diode_SMD:D_SOD-323"),
)


def footprint_of(package: str) -> str | None:
    """KiCad's name for a package; a library:name is taken as it is."""
    text = (package or "").strip()
    if ":" in text:
        return text
    return next((lib for pattern, lib in PACKAGES if re.fullmatch(pattern, text, re.I)), None)


@lru_cache(maxsize=256)
def _parse(file: str, stamp: int) -> tuple:
    with open(file, encoding="utf-8") as f:
        tree = sexpr.parse(f.read())
    out = []
    for pad in sexpr.children(tree, "pad"):
        at, size = sexpr.values(pad, "at"), sexpr.values(pad, "size")
        if str(pad[1]) and len(at) >= 2:
            turned = len(at) > 2 and round(float(at[2]) / 90) % 2
            out.append((str(pad[1]), float(at[0]), float(at[1]), *(float(v) for v in (size[::-1] if turned else size))))
    return tuple(out)


def library_pads(index, lib_id: str) -> tuple:
    """(number, x, y, width, height) of a footprint's pads, in mm, seen from above."""
    file = index._file(lib_id, index.entries)
    if file is None:
        raise ToolInputError(f"KiCad has no footprint {lib_id!r}.", remedy="Find its name with search_footprints.")
    pads = _parse(str(file), file.stat().st_mtime_ns)
    # a large pad is drawn with small ones for its paste, and with others for its heat: keep the largest of each number
    best: dict = {}
    for p in pads:
        if p[0] not in best or p[3] * p[4] > best[p[0]][3] * best[p[0]][4]:
            best[p[0]] = p
    if lib_id.split(":")[1].startswith(("SOT-89", "TO-252", "TO-263", "SOT-223")):
        return tuple(sorted(pads, key=lambda p: -p[3] * p[4]))[:4 if lib_id.split(":")[1].startswith(("SOT-89", "SOT-223")) else 3]
    return tuple(best.values())


def metal(face, ink):
    """Where pads, solder and leads are seen, 0 to 1, on a grid of CELL_MM from the board's corner."""
    from .board_nets import _mask_hue  # noqa: PLC0415
    cv2, np = _cv()
    img = cv2.GaussianBlur(face.img, (0, 0), max(.5, .04 * face.k))
    high, low = img.max(axis=2).astype(np.float32), img.min(axis=2).astype(np.float32)
    (x0, y0), (x1, y1) = np.maximum(face.px([[1, 1], [face.size[0] - 1, face.size[1] - 1]]), 0).astype(int)
    board = np.zeros(img.shape[:2], bool)
    board[y0:y1, x0:x1] = True
    seen = (~_mask_hue(img, board)) & (high > METAL_LEVEL) & ~ink & (low < 235)
    w, h = (int(round(s / CELL_MM)) for s in face.size)
    m = np.float64([[face.k * CELL_MM, 0, face.origin[0]], [0, face.k * CELL_MM, face.origin[1]]])
    return cv2.warpAffine(seen.astype(np.float32), m, (w, h), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP)


class Fitter:
    """Lays footprints on the metal of one face."""

    def __init__(self, face, ink):
        cv2, _ = _cv()
        self.metal = metal(face, ink)
        self.sum = cv2.integral(self.metal)
        self.face = face

    def _mean(self, x, y, w, h):
        """Mean metal in boxes centred at x, y (arrays, mm)."""
        _, np = _cv()
        rows, cols = self.metal.shape
        x0, x1 = (np.clip(np.round((x + s * w / 2) / CELL_MM), 0, cols).astype(int) for s in (-1, 1))
        y0, y1 = (np.clip(np.round((y + s * h / 2) / CELL_MM), 0, rows).astype(int) for s in (-1, 1))
        total = self.sum[y1, x1] - self.sum[y0, x1] - self.sum[y1, x0] + self.sum[y0, x0]
        return total / np.maximum((x1 - x0) * (y1 - y0), 1)

    def fit(self, pads, at, rotation=None, pin1=None, shift=SHIFT_MM):
        """The pads laid on the metal: {number: (x, y, w, h)}, the score, the turn that fits, and
        where the footprint's own origin lies."""
        _, np = _cv()
        base = np.array([p[1:] for p in pads], float)
        near = np.arange(-shift, shift + 1e-6, .1)
        ox, oy = (g.ravel()[:, None] for g in np.meshgrid(near, near))
        best = None
        # a rigid many-pinned package is not stretched, or its pins would slip by one
        for turn in (0, 90, 180, 270) if rotation is None else (rotation,):
            a = np.deg2rad(turn)
            x = base[:, 0] * np.cos(a) + base[:, 1] * np.sin(a)
            y = -base[:, 0] * np.sin(a) + base[:, 1] * np.cos(a)
            across = round(turn / 90) % 2
            w, h = (base[:, 3], base[:, 2]) if across else (base[:, 2], base[:, 3])
            # beside a slender pad lies the next one: only its ends tell where it is
            fw, fh = 2 * FRAME_MM * (h < 2 * w + 1e-6), 2 * FRAME_MM * (w < 2 * h + 1e-6)
            one = np.hypot(*(np.array([x[0], y[0]]) + at - pin1)) if pin1 is not None else 0
            for sx in STRETCH:
                for sy in STRETCH:
                    if len(base) > 3 and not (.99 < sx < 1.1 and .99 < sy < 1.1) or len(base) > 16 and (sx != 1 or sy != 1):
                        continue
                    if np.ptp(x) < .1 and sx != 1 or np.ptp(y) < .1 and sy != 1:
                        continue
                    px, py = at[0] + ox + x * sx, at[1] + oy + y * sy
                    inside = self._mean(px, py, w, h)
                    outer = self._mean(px, py, w + fw, h + fh)
                    area, large = w * h, (w + fw) * (h + fh)
                    ring = (outer * large - inside * area) / (large - area)
                    score = (inside - ring).mean(1) + .3 * (inside.min(1) - 1) - .2 * np.hypot(ox, oy)[:, 0] - .1 * abs(sx - 1) - .1 * abs(sy - 1) - .15 * one
                    i = int(score.argmax())
                    if best is None or score[i] > best[0]:
                        best = (float(score[i]), px[i], py[i], w, h, turn, float(inside[i].mean() - ring[i].mean()),
                                [float(at[0] + ox[i, 0]), float(at[1] + oy[i, 0])])
        _, px, py, w, h, turn, clear, origin = best
        placed: dict = {}
        for p, *box in zip(pads, px, py, w, h):
            placed.setdefault(p[0], []).append([round(float(v), 2) for v in box])
        # KiCad turns a footprint over top to bottom, so on the back its angle runs the other way from half a turn
        return placed, round(clear, 2), (180 - turn) % 360 if self.face.name == "back" else turn, origin

    def unexplained(self, boxes) -> list[list[float]]:
        """Metal the size of a pad under none of these boxes: [x, y, width, height] in mm, largest first."""
        cv2, np = _cv()
        left = (self.metal > .5).astype(np.uint8)
        for x, y, w, h in boxes:
            a, b = np.array([x - w / 2 - .4, y - h / 2 - .4]), np.array([x + w / 2 + .4, y + h / 2 + .4])
            (x0, y0), (x1, y1) = np.maximum(a / CELL_MM, 0).astype(int), np.maximum(b / CELL_MM, 0).astype(int)
            left[y0:y1, x0:x1] = 0
        left = cv2.morphologyEx(left, cv2.MORPH_OPEN, np.ones((9, 9), np.uint8))
        count, _, stats, middle = cv2.connectedComponentsWithStats(left)
        out = []
        for i in range(1, count):
            w, h, area = stats[i, 2] * CELL_MM, stats[i, 3] * CELL_MM, stats[i, 4] * CELL_MM ** 2
            if area >= LEFT_MM2 and max(w, h) < 6 and area > .6 * w * h:
                out.append([round(float(v), 1) for v in (*(middle[i] * CELL_MM), w, h)])
        return sorted(out, key=lambda b: -b[2] * b[3])
