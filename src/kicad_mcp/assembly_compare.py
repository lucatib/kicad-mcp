"""Compare photos of boards of the same model with each other, without their design.

Without a design nothing says what is right, only what differs. Every board's photo is laid over the first
board's (prepare_board_photos has squared and scaled them; here they are turned the same way and fitted to
a fraction of a millimetre), and what one board shows that the others do not is reported where it is. With
three boards or more, a place where one board differs and the others agree with each other is that board's
odd one out; with two, the difference belongs to neither. Parts, when their places are known, are also
compared one by one: there or not, turned round, skewed, and against their own symmetry, which a chip
standing on one end (a tombstone) or sitting askew breaks. What the caller reads on the photos (a bridge,
a tombstone, a polarity mark) is checked against the same place on the other boards.
"""
from __future__ import annotations

import math
from pathlib import Path

from . import assembly_check as ac
from . import assembly_quality as aq
from . import board_model
from .board_photos import _cv
from .errors import ToolInputError

DIFF_PX = 10            # pixels per mm of the difference map
FIT = 0.25              # least likeness of a board to the first after fitting
ODD = (1.5, 2.5)        # a pixel differs beyond this, or this many times how much two photos of a board differ
AREA_MM2 = (0.3, 25.0)  # a difference smaller is noise; larger, light or a misfit
SPOT_MM2 = 0.06         # a smaller one still counts when it differs half as much again: a pin 1 dot
EDGE_MM = 0.8           # the board's own edge is left out: photos crop it differently
PRESENT, ABSENT = 0.55, 0.3   # share of the middle of a part's place that is not mask
CENTRE_MM = 0.18        # half the side of that middle: between the pads of the smallest parts
TURNED = 0.2            # a part matches the others this much better turned half round
CHANGED = 0.85          # a part less alike to the others than this differs from them
SKEW_DEG = 8
ASYMMETRIC = 0.3
BRIDGE_SOLDER = 0.35    # share of solder across a gap read as a bridge
TWO_ENDS = ("0201", "0402", "0603", "0805", "1206", "1210", "1812", "2010", "2512", "SOD", "MELF", "SMA", "SMB",
            "SMC", "R_", "C_", "L_", "D_")
SIZES = [  # package: (length, width) in mm with its pads
    ("0201", (0.9, 0.4)), ("0402", (1.5, 0.6)), ("0603", (2.4, 0.9)), ("0805", (3.0, 1.4)),
    ("1206", (4.2, 1.8)), ("1210", (4.2, 2.7)), ("1812", (5.8, 3.4)), ("2010", (6.0, 2.7)), ("2512", (7.4, 3.4)),
    ("SOD-523", (2.0, 0.9)), ("SOD-323", (2.6, 1.4)), ("SOD-123", (3.8, 1.7)), ("MINIMELF", (3.9, 1.7)),
    ("MELF", (5.6, 2.6)), ("SMA", (5.2, 2.8)), ("SMB", (5.6, 3.7)), ("SMC", (8.0, 6.2)),
    ("TO-252", (6.6, 10.0)), ("DPAK", (6.6, 10.0)), ("TO-263", (10.2, 15.0)),
    ("SOT-23", (3.0, 3.0)), ("SOT-89", (4.6, 4.2)), ("SOT-223", (7.0, 6.8)), ("SOIC-8", (6.0, 5.0)),
    ("SOIC-14", (8.7, 6.0)), ("SOIC-16", (9.9, 6.0)), ("TSSOP-16", (5.0, 6.4)), ("TSSOP-20", (6.5, 6.4)),
    ("LQFP-32", (9.0, 9.0)), ("LQFP-48", (9.0, 9.0)), ("LQFP-64", (12.0, 12.0)), ("QFN", (5.0, 5.0)),
]
KINDS = ("bridge", "tombstone", "polarity")
FAMILY = {"presence_differs": "tombstone", "asymmetric": "tombstone", "orientation_differs": "polarity"}
LIMITS = ["Without the design nothing says which board is right: with two boards a difference belongs to "
          "neither, with three or more the odd one out is the board the others disagree with.",
          "A difference can also be light, glare, dust, a different part's marking or a tall part seen from "
          "another angle: look at each one before calling it a fault.",
          "Faults the same on every board (the same part missing on all) are not seen by comparing."]


# --- the boards --------------------------------------------------------------------------


class _Board:
    def __init__(self, source: str, label: str):
        self.folder, self.report = ac.prepared(source)
        self.label = label
        self.faces = {f: ac._load(self.folder, self.report, f) for f in ("front", "back")
                      if f in self.report["faces"]}
        to_front = (self.report.get("alignment") or {}).get("to_front_mm")
        self.to_front = to_front
        self.fit: dict[str, dict] = {}       # face: matrix from the first board's picture px to this one's


def _hp(img, sigma_px: float):
    cv2, np = _cv()
    g = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32)
    return g - cv2.GaussianBlur(g, (0, 0), sigma_px)


def _area(pic, shape, scale: float, edge_mm: float = EDGE_MM):
    """The board's own area on a picture of `shape`, at `scale` of the picture's pixels."""
    _, np = _cv()
    m = np.zeros(shape, bool)
    a = (pic.px([[edge_mm, edge_mm]])[0] * scale).astype(int)
    b = (pic.px([[pic.size[0] - edge_mm, pic.size[1] - edge_mm]])[0] * scale).astype(int)
    m[max(0, a[1]):max(0, b[1]), max(0, a[0]):max(0, b[0])] = True
    return m


def _ncc(a, b, where) -> float:
    _, np = _cv()
    x, y = a[where], b[where]
    x, y = x - x.mean(), y - y.mean()
    d = math.sqrt(float((x * x).sum() * (y * y).sum()))
    return float((x * y).sum() / d) if d > 0 else 0.0


def _fit(ref, pic) -> tuple[object, float, str]:
    """The matrix from the first board's picture pixels to this one's, how alike they then are, and the turn."""
    cv2, np = _cv()
    W, H = ref.size
    w, h = pic.size
    mine = [[0, 0], [w, 0], [w, h], [0, h]]
    theirs = [[0, 0], [W, 0], [W, H], [0, H]]
    small = .5
    a = cv2.resize(_hp(ref.img, 1.5 * ac.PX), None, fx=small, fy=small, interpolation=cv2.INTER_AREA)
    b = cv2.resize(_hp(pic.img, 1.5 * ac.PX), None, fx=small, fy=small, interpolation=cv2.INTER_AREA)
    inside = _area(ref, a.shape, small, 2.0)
    best = None
    for turn in range(4):
        to = mine[turn:] + mine[:turn]
        sides = [math.dist(to[0], to[1]), math.dist(to[1], to[2])]
        if abs(sides[0] - W) > .15 * W or abs(sides[1] - H) > .15 * H:
            continue
        mm = cv2.getAffineTransform(np.float32(theirs[:3]), np.float32(to[:3]))
        # ref px -> ref mm -> board mm -> board px
        lin = mm[:, :2]
        o_r, o_b = np.array(ref.origin), np.array(pic.origin)
        m = np.zeros((2, 3))
        m[:, :2] = lin
        m[:, 2] = lin @ (-o_r / ac.PX) * ac.PX + mm[:, 2] * ac.PX + o_b
        ms = m.copy()
        ms[:, 2] *= small
        seen = cv2.warpAffine(b, ms, (a.shape[1], a.shape[0]), flags=cv2.WARP_INVERSE_MAP | cv2.INTER_LINEAR)
        score = _ncc(a, seen, inside)
        if best is None or score > best[1]:
            best = (ms, score, turn)
    if best is None:
        return None, 0.0, ""
    ms, score, turn = best
    warp = np.float32(ms)
    try:
        _, warp = cv2.findTransformECC(a, b, warp, cv2.MOTION_AFFINE,
                                       (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 200, 1e-6),
                                       _area(pic, b.shape, small, 2.0).astype(np.uint8), 5)
        seen = cv2.warpAffine(b, warp, (a.shape[1], a.shape[0]), flags=cv2.WARP_INVERSE_MAP | cv2.INTER_LINEAR)
        fitted = _ncc(a, seen, inside)
        if fitted > score:
            ms, score = warp.astype(float), fitted
    except cv2.error:
        pass
    m = np.asarray(ms, float).copy()
    m[:, 2] /= small
    return m, score, ("as the first", "turned a quarter", "turned half round", "turned three quarters")[turn]


def _warp(img, m, shape, nearest: bool = False):
    cv2, _ = _cv()
    flag = cv2.INTER_NEAREST if nearest else cv2.INTER_LINEAR
    return cv2.warpAffine(img, m, (shape[1], shape[0]), flags=cv2.WARP_INVERSE_MAP | flag,
                          borderMode=cv2.BORDER_REPLICATE)


def _mm_of(pic, px):
    _, np = _cv()
    return (np.asarray(px, float) - pic.origin) / ac.PX


def _own(board: _Board, face: str, ref_pic, ref_mm):
    """A point in mm of the first board's picture, in mm of this board's own picture."""
    _, np = _cv()
    m = board.fit[face]
    px = ref_pic.px(np.asarray(ref_mm, float).reshape(-1, 2))
    return _mm_of(board.faces[face], px @ m[:, :2].T + m[:, 2])


def _from_own(board: _Board, face: str, ref_pic, own_mm):
    _, np = _cv()
    m = np.vstack([board.fit[face], [0, 0, 1]])
    inv = np.linalg.inv(m)[:2]
    px = board.faces[face].px(np.asarray(own_mm, float).reshape(-1, 2))
    return _mm_of(ref_pic, px @ inv[:, :2].T + inv[:, 2])


# --- differences over the whole face -----------------------------------------------------------


def _features(img, mask, inside):
    """Lightness against its surroundings, and colour against the board's mask, in robust deviations."""
    cv2, np = _cv()
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    light = lab[..., 0] - cv2.GaussianBlur(lab[..., 0], (0, 0), 2 * DIFF_PX)
    out = [light]
    board = mask & inside
    for c in (1, 2):
        ref = np.median(lab[..., c][board]) if board.any() else np.median(lab[..., c][inside])
        out.append(lab[..., c] - ref)
    f = np.stack(out, -1)
    spread = 1.4826 * np.median(np.abs(f[inside] - np.median(f[inside], 0)), 0) + np.array([2, 1, 1], np.float32)
    return f / spread


def _glare(img):
    cv2, np = _cv()
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    return (hsv[..., 2] > 240) & (hsv[..., 1] < 35)


def _distance(f, c):
    """Per pixel, how far f is from c, letting f move by one pixel each way."""
    _, np = _cv()
    best = None
    for dy in (-1, 0, 1):
        for dx in (-1, 0, 1):
            d = np.sqrt(((np.roll(f, (dy, dx), (0, 1)) - c) ** 2).sum(-1))
            best = d if best is None else np.minimum(best, d)
    return best


def _regions(boards: list[_Board], face: str, ref_pic, warped: dict, masks: dict) -> tuple[dict, dict]:
    """Findings, per board, where its picture differs from the others'; and how much of the face was compared."""
    cv2, np = _cv()
    small = DIFF_PX / ac.PX
    shape = (int(ref_pic.img.shape[0] * small), int(ref_pic.img.shape[1] * small))
    inside = _area(ref_pic, shape, small)
    imgs = {b.label: cv2.resize(warped[b.label], (shape[1], shape[0]), interpolation=cv2.INTER_AREA) for b in boards}
    mks = {b.label: cv2.resize(masks[b.label].astype(np.uint8), (shape[1], shape[0]),
                               interpolation=cv2.INTER_NEAREST) > 0 for b in boards}
    glare = np.zeros(shape, bool)
    for img in imgs.values():
        glare |= _glare(img)
    glare = cv2.dilate(glare.astype(np.uint8), np.ones((5, 5), np.uint8)) > 0
    usable = inside & ~glare
    feats = {k: _features(img, mks[k], inside) for k, img in imgs.items()}
    labels = list(feats)
    out: dict[str, list] = {k: [] for k in labels}
    stats = {"compared": round(float(usable.sum() / max(1, inside.sum())), 2)}
    if len(labels) < 2:
        return out, stats
    stack = np.stack([feats[k] for k in labels])
    diffs = {}
    for i, k in enumerate(labels):
        if len(labels) == 2:
            consensus = stack[1 - i]
        else:
            consensus = np.median(np.delete(stack, i, 0), 0)
        diffs[k] = cv2.GaussianBlur(_distance(stack[i], consensus), (0, 0), .7)
    # two photos of the same board differ a little everywhere: what stands well above that is a difference
    odd = max(ODD[0], ODD[1] * float(np.median([np.percentile(d[usable], 99) for d in diffs.values()])))
    stats["threshold"] = round(odd, 2)
    per_mm2 = DIFF_PX * DIFF_PX
    done_pair = False
    for k in labels:
        if len(labels) == 2 and done_pair:
            break
        hot = ((diffs[k] > odd) & usable).astype(np.uint8)
        n, lab, st, _ = cv2.connectedComponentsWithStats(hot, connectivity=8)
        for c in range(1, n):
            area = st[c, cv2.CC_STAT_AREA] / per_mm2
            if area < SPOT_MM2:
                continue
            region = lab == c
            mine = float(diffs[k][region].mean())
            if area < AREA_MM2[0] and mine < 1.5 * odd:
                continue
            x, y, w, h = st[c, :4]
            box_px = np.array([[x, y], [x + w, y + h]], float) / small
            box = [*_mm_of(ref_pic, box_px[0]), *_mm_of(ref_pic, box_px[1])]
            centre = [(box[0] + box[2]) / 2, (box[1] + box[3]) / 2]
            conf = float(np.clip(.4 + .5 * (mine / odd - 1), .3, .85))
            if area > AREA_MM2[1]:
                out[k].append(("unknown", "differs", .3, centre, box, "a large area differs: light, glare or a "
                               "misfit of the photos", None))
                continue
            if len(labels) == 2:
                other = labels[1] if k == labels[0] else labels[0]
                for who, against in ((k, other), (other, k)):
                    out[who].append(("differs", "differs", conf, centre, box,
                                     f"differs from board {against} here", False))
                continue
            others = [float(diffs[o][region].mean()) for o in labels if o != k]
            agree = sum(o < .6 * odd for o in others)
            if agree == len(others):
                out[k].append(("differs", "differs", conf * agree / (agree + 1), centre, box,
                               f"differs here from the {agree} other boards, which agree with each other", True))
            elif mine >= max(others):
                out[k].append(("unknown", "differs", .3, centre, box,
                               "the boards do not agree with each other here", None))
        done_pair = True
    return out, stats


# --- parts ---------------------------------------------------------------------------------


def _size(package: str | None) -> tuple[float, float] | None:
    name = (package or "").upper().replace(" ", "")
    for key, size in SIZES:
        if key in name:
            return size
    return None


def _two_ends(part: dict) -> bool:
    name = (part.get("package") or "").upper()
    return any(k.upper() in name for k in TWO_ENDS) and "SOT" not in name and "SOIC" not in name


def _parts(given, path, ref_board: _Board) -> list[dict]:
    """Places to compare, in mm of the first board's pictures: [{ref, face, at, size, package}]."""
    _, np = _cv()
    out = []
    if given is not None:
        if not isinstance(given, list):
            raise ToolInputError("parts must be a list.", remedy='e.g. [{"ref": "C3", "face": "front", '
                                                                 '"at_mm": [12.1, 8.4], "size_mm": [2.4, 0.9]}]')
        for i, p in enumerate(given, 1):
            if not isinstance(p, dict) or not isinstance(p.get("ref"), str) or not aq.finite(p.get("at_mm"), 2) \
                    or p.get("face", "front") not in ("front", "back"):
                raise ToolInputError(f"Part {i} needs 'ref', 'face' (front or back) and 'at_mm' [x, y].",
                                     remedy="at_mm is the part's middle in mm of the first board's picture.")
            size = p.get("size_mm")
            if size is not None and not (aq.finite(size, 2) and min(size) > 0):
                raise ToolInputError(f"Part {i}: 'size_mm' must be [length, width] in mm.")
            out.append({"ref": p["ref"], "face": p.get("face", "front"), "at": [float(v) for v in p["at_mm"]],
                        "size": size or _size(p.get("package")) or (2.0, 2.0), "package": p.get("package") or "",
                        "lies_as_given": size is not None})
    elif path:
        model = board_model._open(path)[1]
        for p in model.get("parts", []):
            if not p.get("position_mm"):
                continue
            face = p.get("side") or "front"
            at = np.float64(p["position_mm"])
            if face == "back":
                if ref_board.to_front is None:
                    continue
                t = np.float64(ref_board.to_front)
                at = np.linalg.solve(t[:, :2], at - t[:, 2])
            out.append({"ref": p["ref"], "face": face, "at": [float(v) for v in at],
                        "size": _size(p.get("package")) or (2.0, 2.0), "package": p.get("package") or ""})
    return [p for p in out if p["face"] in ref_board.faces]


def _inside(place: dict, point) -> bool:
    hx, hy = _halves(place, .15)
    return abs(point[0] - place["at"][0]) <= hx and abs(point[1] - place["at"][1]) <= hy


def _cut(img, pic, centre_mm, half_mm):
    """The pixels around a point; `half_mm` is a number, or (along x, along y)."""
    _, np = _cv()
    c = pic.px([centre_mm])[0]
    hx, hy = (half_mm, half_mm) if np.isscalar(half_mm) else half_mm
    rx, ry = int(round(hx * ac.PX)), int(round(hy * ac.PX))
    x, y = int(round(c[0])), int(round(c[1]))
    h, w = img.shape[:2]
    if x - rx < 0 or y - ry < 0 or x + rx + 1 > w or y + ry + 1 > h:
        return None
    return img[y - ry:y + ry + 1, x - rx:x + rx + 1]


def _halves(place: dict, grow: float):
    """Half the part's size along x and y, grown; a square when the way it lies is not known."""
    sx, sy = place["size"]
    if not place.get("lies_as_given"):
        sx = sy = max(sx, sy)
    return sx / 2 + grow, sy / 2 + grow


def _match(template, image) -> float:
    cv2, np = _cv()
    if template is None or image is None or template.shape[0] > image.shape[0] or \
            template.shape[1] > image.shape[1]:
        return 0.0
    if float(template.std()) < 1e-3 or float(image.std()) < 1e-3:
        return 0.0
    return float(cv2.matchTemplate(image, template, cv2.TM_CCOEFF_NORMED).max())


def _turn(grey) -> float | None:
    """The angle of the strongest straight edges, within +-45 degrees; None when there are none."""
    cv2, np = _cv()
    gx, gy = cv2.Sobel(grey, cv2.CV_32F, 1, 0), cv2.Sobel(grey, cv2.CV_32F, 0, 1)
    z = (gx + 1j * gy).ravel()
    power = np.abs(z) ** 2
    if power.sum() <= 0:
        return None
    four = (power * np.exp(4j * np.angle(z))).sum() / power.sum()
    if abs(four) < .25:
        return None
    return float(math.degrees(np.angle(four) / 4))


def _symmetry(grey, half_px: int) -> float:
    """How alike a part is to itself turned half round, letting the middle be off by half a millimetre."""
    cv2, _ = _cv()
    if grey is None:
        return 0.0
    n, m = grey.shape[:2]
    inner = grey[half_px:n - half_px, half_px:m - half_px]
    if min(inner.shape[:2]) < 4:
        return 0.0
    return _match(cv2.rotate(inner, cv2.ROTATE_180), grey)


def _compare_parts(boards: list[_Board], face: str, ref_pic, warped: dict, masks: dict, parts: list[dict]):
    """For each board, its findings on the listed parts of this face."""
    cv2, np = _cv()
    out = {b.label: [] for b in boards}
    greys = {k: cv2.cvtColor(img, cv2.COLOR_BGR2GRAY).astype(np.float32) for k, img in warped.items()}
    labs = {k: cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32) for k, img in warped.items()}
    labels = list(warped)
    slack = .5
    for p in [q for q in parts if q["face"] == face]:
        half = _halves(p, .15)
        wider = (half[0] + slack, half[1] + slack)
        box = [p["at"][0] - half[0], p["at"][1] - half[1], p["at"][0] + half[0], p["at"][1] + half[1]]
        inner = CENTRE_MM
        crops, covers, wide, colour, colour_wide = {}, {}, {}, {}, {}
        for k in labels:
            crops[k] = _cut(greys[k], ref_pic, p["at"], half)
            wide[k] = _cut(greys[k], ref_pic, p["at"], wider)
            colour[k] = _cut(labs[k], ref_pic, p["at"], half)
            colour_wide[k] = _cut(labs[k], ref_pic, p["at"], wider)
            m = _cut(masks[k].astype(np.uint8), ref_pic, p["at"], inner)
            covers[k] = None if m is None else 1 - float(m.mean())
        if any(c is None for c in crops.values()):
            continue
        kw = {"box_mm": box, "ref": p["ref"]}
        present = {k for k, c in covers.items() if c is not None and c >= PRESENT}
        absent = {k for k, c in covers.items() if c is not None and c <= ABSENT}
        if present and absent:
            minority = absent if len(absent) < len(present) else present if len(present) < len(absent) else None
            for k in labels:
                if k not in present | absent:
                    continue
                odd = minority is not None and k in minority and len(labels) >= 3
                if minority is not None and k not in minority:
                    continue
                what = "no part body here: missing, or standing on one end" if k in absent else "a part here"
                others = sorted((present if k in absent else absent))
                out[k].append(("differs", "presence_differs", .7 if odd else .5, p["at"],
                               f"{what}; boards {', '.join(others)} differ", odd, kw))
            continue
        if absent == set(labels):
            continue
        # turned round, against the others
        sym = {}
        angles = {}
        for k in labels:
            sym[k] = _symmetry(wide[k], int(slack * ac.PX))
            angles[k] = _turn(crops[k])
        for k in labels:
            others = [o for o in labels if o != k]
            if not others:
                break
            cons = np.median(np.stack([colour_wide[o] for o in others]), 0).astype(np.float32)
            same = _match(colour[k], cons)
            turned = _match(cv2.rotate(colour[k], cv2.ROTATE_180), cons)
            # clearly better turned round; or, on a part that differs from the others, a little better
            if turned > .35 and (turned - same > TURNED or (same < CHANGED and turned - same > .02)):
                odd = len(others) >= 2 and all(_match(colour[x], colour_wide[y]) > CHANGED
                                               for i, x in enumerate(others) for y in others[i + 1:])
                out[k].append(("differs", "orientation_differs", float(min(.85, .4 + 2 * (turned - same))), p["at"],
                               "turned half round against " + ("the other boards" if len(others) > 1 else
                                                               f"board {others[0]}"), odd or None,
                               {**kw, "likeness": round(same, 2), "turned_likeness": round(turned, 2)}))
                continue
            mine, theirs = angles[k], [angles[o] for o in others if angles[o] is not None]
            if mine is not None and theirs:
                d = (mine - float(np.median(theirs)) + 45) % 90 - 45
                if abs(d) >= SKEW_DEG:
                    odd = len(theirs) >= 2 and np.ptp(theirs) < SKEW_DEG
                    out[k].append(("differs", "skew_differs", .5, p["at"],
                                   f"its edges are turned {d:+.0f} degrees against the other boards", odd or None,
                                   {**kw, "turn_deg": round(d)}))
                    continue
            if _two_ends(p):
                rest = [sym[o] for o in others]
                if sym[k] < float(np.median(rest)) - ASYMMETRIC and sym[k] < .5:
                    odd = len(rest) >= 2 and min(rest) > sym[k] + ASYMMETRIC
                    out[k].append(("differs", "asymmetric", .5, p["at"],
                                   "less alike to itself turned half round than on the other boards: a raised "
                                   "end (tombstone), a skew or one end without solder", odd or None,
                                   {**kw, "symmetry": round(sym[k], 2)}))
        if len(labels) == 1 and _two_ends(p):
            k = labels[0]
            out[k].append(("symmetry", sym[k], p, kw))
    # one board: its parts against the others of the same package
    if len(labels) == 1:
        k = labels[0]
        rows = [r for r in out[k] if r[0] == "symmetry"]
        out[k] = [r for r in out[k] if r[0] != "symmetry"]
        groups: dict[str, list] = {}
        for _, s, p, kw in rows:
            groups.setdefault(p["package"].upper() or "?", []).append((s, p, kw))
        for group in groups.values():
            values = [s for s, _, _ in group]
            for s, p, kw in group:
                peers = [v for v in values if v is not s]
                if len(peers) >= 3 and aq.robust_outlier(-s, [-v for v in peers]) >= 3 and s < .4:
                    out[k].append(("differs", "asymmetric", .4, p["at"],
                                   "less alike to itself turned half round than the other parts of its package: a "
                                   "raised end (tombstone), a skew or one end without solder", None,
                                   {**kw, "symmetry": round(s, 2)}))
    return out


# --- what the caller read ----------------------------------------------------------------------


def _checked(readings, labels: list[str], boards: dict, places: dict) -> list[dict]:
    if readings is None:
        return []
    if not isinstance(readings, list):
        raise ToolInputError("readings must be a list.")
    for i, r in enumerate(readings, 1):
        def bad(message: str, remedy: str | None = None):
            raise ToolInputError(f"Reading {i}: {message}", remedy=remedy)
        if not isinstance(r, dict) or r.get("kind") not in KINDS:
            bad(f"'kind' must be one of {', '.join(KINDS)}.", "Without a design solder cannot be judged pad by pad.")
        if r.get("board") not in labels:
            bad(f"there is no board {r.get('board')!r}.", f"Boards: {', '.join(labels)}.")
        if r.get("face", "front") not in boards[r["board"]].faces:
            bad(f"board {r['board']} has no photo of the {r.get('face')}.")
        if r["kind"] == "bridge":
            b = r.get("between_mm")
            if not (isinstance(b, list) and len(b) == 2 and all(aq.finite(p, 2) for p in b)):
                bad("a bridge needs 'between_mm': [[x, y], [x, y]], the middles of the two pads.")
        else:
            if r.get("ref") not in places and not aq.finite(r.get("at_mm"), 2):
                bad("give the part's 'ref' from parts, or its middle as 'at_mm'.")
        if r["kind"] == "polarity" and not aq.finite(r.get("mark_mm"), 2):
            bad("'mark_mm' must be [x, y], where the mark is seen.")
    return readings


def _band(pic, a_mm, b_mm, shape):
    """Pixels along the middle 60 % of the line between two points, 0.12 mm wide."""
    cv2, np = _cv()
    a, b = pic.px([a_mm])[0], pic.px([b_mm])[0]
    p, q = a + .2 * (b - a), a + .8 * (b - a)
    m = np.zeros(shape, np.uint8)
    cv2.line(m, tuple(int(v) for v in np.round(p)), tuple(int(v) for v in np.round(q)), 1,
             max(1, round(.12 * ac.PX)))
    return m > 0


def _readings(readings, boards: dict, ref_pics: dict, warped: dict, masks: dict, places: dict) -> dict:
    cv2, np = _cv()
    out = {k: [] for k in boards}
    labels = list(boards)
    marks: dict[str, list] = {}
    for r in readings:
        k, face = r["board"], r.get("face", "front")
        src = {"source": "reading"}
        ref_pic = ref_pics[face]
        others = [o for o in labels if o != k and face in warped and o in warped[face]]
        if r["kind"] == "bridge":
            a, b = _from_own(boards[k], face, ref_pic, r["between_mm"])
            band = _band(ref_pic, a, b, masks[face][k].shape)
            centre = (a + b) / 2
            box = [*(np.minimum(a, b) - .2), *(np.maximum(a, b) + .2)]

            def look(label):
                return (float(masks[face][label][band].mean()),
                        float(aq.metal(warped[face][label])[band].mean()))
            mask, solder = look(k)
            theirs = [look(o) for o in others]
            if mask >= .5:
                out[k].append(("refuted", "bridge", .6, centre, "the solder mask shows across the gap", None,
                               {"box_mm": box, **src}))
            elif solder < BRIDGE_SOLDER:
                out[k].append(("unknown", "bridge", .3, centre, "neither mask nor solder fills the gap", None,
                               {"box_mm": box, **src}))
            elif theirs and all(m >= .5 for m, _ in theirs):
                out[k].append(("defect", "bridge", min(.85, .5 + .1 * len(theirs)), centre,
                               f"solder across the gap, where the other {len(theirs)} boards show mask", None,
                               {"box_mm": box, **src}))
            else:
                out[k].append(("unknown", "bridge", .4, centre, "the other boards look the same here: a joint, a "
                               "track or pins joined on purpose" if theirs else "no other board to compare with: "
                               "the pads may share a net", None, {"box_mm": box, **src}))
            continue
        if r.get("ref") in places:
            place = places[r["ref"]]
            at, size = np.array(place["at"]), place["size"]
        else:
            at = _from_own(boards[k], face, ref_pic, [r["at_mm"]])[0]
            size = r.get("size_mm") or (2.0, 2.0)
        place = places.get(r.get("ref")) or {"size": size, "lies_as_given": r.get("size_mm") is not None}
        half = _halves(place, .15)
        box = [at[0] - half[0], at[1] - half[1], at[0] + half[0], at[1] + half[1]]
        kw = {"box_mm": box, "ref": r.get("ref"), **src}
        if r["kind"] == "tombstone":
            # a part standing on one end does not lie on its place: the mask shows under where its body should be
            inner = CENTRE_MM
            cover = {o: 1 - float(_cut(masks[face][o].astype(np.uint8), ref_pic, at, inner).mean())
                     for o in [k, *others]}
            lab = {o: cv2.cvtColor(warped[face][o], cv2.COLOR_BGR2LAB).astype(np.float32) for o in [k, *others]}
            alike = (_match(_cut(lab[k], ref_pic, at, half), np.median(np.stack(
                [_cut(lab[o], ref_pic, at, (half[0] + .5, half[1] + .5)) for o in others]), 0).astype(np.float32))
                if others else None)
            rest = [cover[o] for o in others]
            if rest and cover[k] <= ABSENT and min(rest) >= PRESENT:
                out[k].append(("defect", "tombstone", .5 + .1 * min(3, len(rest)), at, "the mask shows under its "
                               f"place, where the other {len(rest)} boards have a body: it does not lie on its pads",
                               None, {**kw, "cover": round(cover[k], 2)}))
            elif alike is not None and alike >= CHANGED:
                out[k].append(("refuted", "tombstone", .5, at, "it looks like the other boards' part", None, kw))
            else:
                out[k].append(("unknown", "tombstone", .4, at, "the photos do not settle it", None, kw))
            continue
        mark = _from_own(boards[k], face, ref_pic, [r["mark_mm"]])[0]
        key = r.get("ref") or f"{face}:{round(at[0])},{round(at[1])}"
        marks.setdefault(key, []).append((k, mark - at, at, kw))
    for key, seen in marks.items():
        if len(seen) < 2:
            k, _, at, kw = seen[0]
            out[k].append(("unknown", "polarity", .3, at, "read on this board only: nothing to compare with", None,
                           kw))
            continue
        for k, v, at, kw in seen:
            others = [w for o, w, _, _ in seen if o != k]
            agree = sum(float(np.dot(v, w)) > 0 for w in others)
            if agree == len(others):
                out[k].append(("pass", "polarity", .6, at, "its mark is at the same end as on the other boards", None,
                               kw))
            elif agree * 2 > len(others):
                out[k].append(("pass", "polarity", .4, at, f"its mark is at the same end as on {agree} of the "
                               f"{len(others)} other boards", None, kw))
            elif agree * 2 < len(others):
                odd = len(others) - agree >= 2
                out[k].append(("differs", "orientation_differs", .7 if odd else .5, at, "its mark is at the other "
                               f"end from {len(others) - agree} of the {len(others)} other boards'", odd, kw))
            else:
                out[k].append(("differs", "orientation_differs", .4, at, "the boards are split on where its mark is",
                               False, kw))
    return out


# --- the tool -----------------------------------------------------------------------------------


def compare(sources: list[str], labels: list[str] | None = None, parts: list[dict] | None = None,
            path: str | None = None, readings: list[dict] | None = None, output_dir: str | None = None,
            supplier: str | None = None) -> tuple[dict, list[bytes]]:
    """Compare boards of one model with each other; write a report and annotated pictures per board."""
    _, np = _cv()
    if isinstance(sources, str):
        sources = [sources]
    if not isinstance(sources, list) or not sources or not all(isinstance(s, str) for s in sources):
        raise ToolInputError("sources must list the folders of prepare_board_photos, one per board.")
    if labels is not None and (not isinstance(labels, list) or len(labels) != len(sources)):
        raise ToolInputError("labels must name each board, in the order of sources.")
    names = [aq.label_of(n) for n in (labels or [Path(s).expanduser().resolve().name for s in sources])]
    if len(set(names)) != len(names):
        names = [f"{i + 1}-{n}" for i, n in enumerate(names)] if labels is None else names
        if len(set(names)) != len(names):
            raise ToolInputError("Two boards have the same label.", remedy="Give each board its own label.")
    boards = [_Board(s, n) for s, n in zip(sources, names)]
    first = boards[0]
    by = {b.label: b for b in boards}
    places_list = _parts(parts, path, first)
    places = {p["ref"]: p for p in places_list}
    readings = _checked(readings, names, by, places)
    out_dir = Path(output_dir).expanduser().resolve() if output_dir else first.folder.parent / "assembly_compare"
    rows: dict[str, list] = {b.label: [] for b in boards}
    fits: dict[str, dict] = {b.label: {} for b in boards}
    warped, masks, ref_pics, coverage = {}, {}, {}, {}
    for face, ref_pic in first.faces.items():
        if ref_pic is None:
            continue
        ref_pics[face] = ref_pic
        warped[face], masks[face] = {}, {}
        shape = ref_pic.img.shape[:2]
        for b in boards:
            pic = b.faces.get(face)
            if pic is None:
                fits[b.label][face] = "no photo"
                continue
            if b is first:
                m, likeness, how = np.float64([[1, 0, 0], [0, 1, 0]]), 1.0, "the first"
            else:
                m, likeness, how = _fit(ref_pic, pic)
            if m is None or likeness < FIT:
                raise ToolInputError(f"The {face} of board {b.label} does not look like that of board {first.label}"
                                     f" (likeness {likeness:.2f}).",
                                     remedy="Compare boards of the same model, photographed the same side up and "
                                            "prepared with the same board_size_mm.")
            b.fit[face] = m
            fits[b.label][face] = {"lies": how, "likeness": round(likeness, 2)}
            warped[face][b.label] = _warp(pic.img, m, shape)
            masks[face][b.label] = _warp(pic.mask.astype(np.uint8), m, shape, nearest=True) > 0
        regions, stats = _regions([b for b in boards if b.label in warped[face]], face, ref_pic, warped[face],
                                  masks[face])
        coverage[face] = stats
        found = _compare_parts([b for b in boards if b.label in warped[face]], face, ref_pic, warped[face],
                               masks[face], places_list)
        here = [p for p in places_list if p["face"] == face]
        for k in warped[face]:
            judged = {r[-1].get("ref") for r in found[k]}
            for status, kind, conf, centre, box, why, odd in regions[k]:
                on = next((p["ref"] for p in here if _inside(p, centre)), None)
                if on in judged and odd:     # counted once, by what was found on the part
                    odd, why = None, why + f"; on {on}, see its own finding"
                rows[k].append((face, status, kind, conf, centre, why, odd, {"box_mm": box, "ref": on}))
            for status, kind, conf, centre, why, odd, kw in found[k]:
                rows[k].append((face, status, kind, conf, centre, why, odd, kw))
    for k, items in _readings_by_face(readings, by, ref_pics, warped, masks, places).items():
        read = {(kw.get("ref"), FAMILY.get(kind, kind)) for _, status, kind, _, _, _, _, kw in items
                if status in ("defect", "differs", "pass") and kw.get("ref")}
        kept = []
        for row in rows[k]:      # a part the caller read is counted once, by the reading
            face, status, kind, conf, centre, why, odd, kw = row
            if odd and (kw.get("ref"), FAMILY.get(kind, kind)) in read:
                row = (face, status, kind, conf, centre, why + "; see the reading of it", None, kw)
            kept.append(row)
        rows[k] = kept + items
    # something to set each board against: other boards, or on one board parts of a package with peers
    packages: dict[str, int] = {}
    for p in places_list:
        if p["face"] in warped and _two_ends(p):
            packages[p["package"].upper() or "?"] = packages.get(p["package"].upper() or "?", 0) + 1
    compared = bool(warped) and (len(boards) > 1 or max(packages.values(), default=0) >= 4)
    reports, images = [], []
    for b in boards:
        findings = []
        for face, status, kind, conf, centre, why, odd, kw in rows[b.label]:
            own = _own(b, face, ref_pics[face], [centre])[0]
            extra = dict(kw)
            if "box_mm" in extra:
                corners = _own(b, face, ref_pics[face], [extra["box_mm"][:2], extra["box_mm"][2:]])
                extra["box_mm"] = [*corners.min(0), *corners.max(0)]
            findings.append(aq.finding(kind, status, conf, face, own, why, odd_one_out=odd, **extra))
        aq.number(findings)
        summary = aq.score(findings, compared=compared)
        report = {"kind": "board", "mode": "without_design", "board": b.label, "supplier": supplier,
                  "photos": str(b.folder), "compared_with": [o.label for o in boards if o is not b],
                  "summary": summary, "faces": fits[b.label], "findings": findings,
                  "coordinates": "at_mm and box_mm are mm on this board's own prepared picture, as view_board_photo "
                                 "shows them.", "limits": LIMITS}
        if len(boards) < 3:
            report["note"] = ("With fewer than three boards no difference can be put down to one board: the score "
                              "counts only defects that readings settled.")
        pics = {}
        for face, pic in b.faces.items():
            if pic is None or face not in b.fit:
                continue
            title = (f"{b.label} {face}: score {summary['score'] if summary['judged'] else 'none (nothing checked)'}, {summary['defects']} defects, "
                     f"{summary['differs']} differences")
            pics[face] = aq.annotate(pic.img, pic.px, pic.size, findings, face, title)
        aq.save(out_dir, b.label, report, pics)
        reports.append(report)
        images += list(pics.values())
    batch = aq.batch([r["report"] for r in reports], supplier)
    result = {"boards": [{"board": r["board"], **r["summary"], "report": r["report"], "pictures": r["pictures"],
                          "worst": [f for f in r["findings"] if f["status"] in ("defect", "differs")][:12]}
                         for r in reports],
              "batch": batch["suppliers"], "faces_compared": coverage, "limits": LIMITS,
              "next": "Look at each difference on view_board_photo; what you read there (a bridge, a tombstone, a "
                      "polarity mark) can be passed back as readings to be checked against the other boards."}
    return result, images


def _readings_by_face(readings, boards, ref_pics, warped, masks, places) -> dict:
    out: dict[str, list] = {k: [] for k in boards}
    for face in ref_pics:
        mine = [r for r in readings if r.get("face", "front") == face]
        if not mine:
            continue
        here = {p: v for p, v in places.items() if v["face"] == face}
        for k, items in _readings(mine, boards, ref_pics, warped, masks, here).items():
            for status, kind, conf, centre, why, odd, kw in items:
                out[k].append((face, status, kind, conf, [float(v) for v in centre], why, odd, kw))
    return out
