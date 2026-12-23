"""Photos of a board's faces made ready to be read: square, to scale, lined up, cut into tiles.

    photos -> the board's four corners -> front.png, back.png (perspective removed, known mm per pixel)
           -> quality check: blurred, glare, tilted, resolution
           -> back-through-front.png: the back as seen through the front, to follow tracks across faces
           -> tiles small enough to read, each with its place on the board in mm

Nothing is recognised here: the calling AI reads the tiles and records what it
sees with update_board_model, where a photo only ever gives hypotheses.
Positions are millimetres from the board's top-left corner seen from the front.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from . import board_model
from .board_scan import FACES, _jpeg, _write_atomic
from .board_scan import landmarks as named_points
from .errors import ToolInputError
from .image._deps import need

MARGIN_MM = 3.0          # kept around the board: connectors overhang its edge
MAX_PX = 8000            # longest side of a prepared picture
TILE_PX = 1400           # longest side of a tile
OVERLAP = 0.1
PART_TILE_MM = 16.0
# (refused beyond, warned beyond)
BLUR_MM = (0.105, 0.09)  # blur radius on the board: the strokes of a marking are about 0.1 mm wide
BLUR_PX_PER_MM = 12      # blur is measured at this scale: at full size noise passes for detail in a blurred photo
GLARE = (0.10, 0.02)     # share of the board burnt out to white
TILT = (1.35, 1.12)      # an edge against the one opposite
PX_PER_MM = (8, 15)      # refused, warned below
FLIPS = {"left-right": ((-1, 0), (0, 1)), "top-bottom": ((1, 0), (0, -1)),
         "left-right and a quarter turn": ((0, 1), (1, 0)), "top-bottom and a quarter turn": ((0, -1), (-1, 0))}
HOW = ("Read the tiles: every part's designator, package, marking exactly as printed, side and position_mm "
       "(front_box_mm says where a tile is; positions are mm from the board's top-left corner seen from the front), "
       "saved with update_board_model. Then trace_board_tracks for the face without parts; follow the other tracks on "
       "view_board_photo and pass their routes to "
       "propose_connections_from_photo, which saves those that hold. Never guess under a part.")


def _cv():
    return need("cv2", "opencv-python"), need("numpy", "numpy")


# --- the photos ----------------------------------------------------------------------


def _load(path: Path):
    cv2, np = _cv()
    if not path.is_file():
        raise ToolInputError(f"No picture at {path}.")
    img = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_COLOR)
    if img is None:
        raise ToolInputError(f"{path.name} is not a picture that can be read.", remedy="Pass a PNG or JPEG file.")
    return img


def _sources(sources: list[str]) -> dict[str, dict]:
    """Each face's picture, with the scale and landmarks a board scan recorded for it."""
    if len(sources) == 1 and Path(sources[0]).expanduser().is_dir():
        folder = Path(sources[0]).expanduser().resolve()
        manifest = folder / "manifest.json"
        if not manifest.is_file():
            raise ToolInputError(f"{folder} is not a board scan: it has no manifest.json.",
                                 remedy="Pass the pictures themselves: [front, back].")
        data = json.loads(manifest.read_text(encoding="utf-8"))
        out = {}
        for face in FACES:
            row = next((r for r in data["faces"].get(face, []) if r["revision"] == data["active"].get(face)), None)
            if row:
                out[face] = {"path": folder / row["file"], "scale": row.get("scale"),
                             "landmarks": row.get("landmarks") or {}}
        if "front" not in out:
            raise ToolInputError("The scan has no accepted front picture.")
        return out
    if not 1 <= len(sources) <= 2:
        raise ToolInputError("sources must be the front and back pictures, the front alone, or a scan's folder.")
    return {f: {"path": Path(s).expanduser().resolve(), "scale": None, "landmarks": {}} for f, s in zip(FACES, sources)}


def _points(value, count: int, what: str) -> list[list[float]]:
    try:
        out = [[float(x), float(y)] for x, y in value]
    except (TypeError, ValueError) as exc:
        raise ToolInputError(f"{what} must be [x, y] points in the photo's pixels.") from exc
    if len(out) != count or not all(math.isfinite(v) for p in out for v in p):
        raise ToolInputError(f"{what} must be {'four' if count == 4 else 'two'} [x, y] points.")
    return out


# --- corners -------------------------------------------------------------------------


def _ordered(quad):
    """Top-left, top-right, bottom-right, bottom-left, whatever the order given."""
    _, np = _cv()
    q = np.asarray(quad, np.float64)
    c = q.mean(axis=0)
    q = q[np.argsort(np.arctan2(q[:, 1] - c[1], q[:, 0] - c[0]))]  # clockwise as seen, from the left's top
    return np.roll(q, -int(np.argmin(q.sum(axis=1))), axis=0)


def find_corners(img):
    """The corners of a rectangular board, or None when they are not certain.

    The board is looked for by the colour of its solder mask, whatever lies
    around or over it, then as what stands out from a plain background.
    """
    cv2, _ = _cv()
    f = min(1.0, 1600 / max(img.shape[:2]))
    small = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA) if f < 1 else img
    for mask in (_solder_mask(small), _foreground(small)):
        quad = _quad(mask) if mask is not None else None
        if quad is not None and (quad := _on_the_edges(small, mask, quad)) is not None:
            return quad / f
    return None


def _solder_mask(img):
    """Where the picture has the board's green or blue; None when it hardly has any."""
    cv2, np = _cv()
    hue, sat, val = cv2.split(cv2.cvtColor(cv2.GaussianBlur(img, (3, 3), 0), cv2.COLOR_BGR2HSV))
    strong = (sat > 100) & (val > 30) & (hue > 35) & (hue < 135)  # neither wood nor skin
    if strong.mean() < 0.02:
        return None
    main = int(np.convolve(np.bincount(hue[strong], minlength=180), np.ones(9), "same").argmax())
    near = np.abs(hue.astype(int) - main) <= 16
    mask = (near & (val > 20) & (sat > max(70, 0.6 * np.median(sat[strong & near])))).astype(np.uint8)
    mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN, np.ones((3, 3), np.uint8))
    return _closed(mask, max(img.shape[:2]) // 40 | 1)  # over the parts and the silkscreen


def _foreground(img):
    """What differs from the colour along the picture's border."""
    cv2, np = _cv()
    lab = cv2.cvtColor(cv2.GaussianBlur(img, (5, 5), 0), cv2.COLOR_BGR2LAB).astype(np.float32)
    b = max(2, min(lab.shape[:2]) // 50)
    border = np.concatenate([lab[:b].reshape(-1, 3), lab[-b:].reshape(-1, 3), lab[:, :b].reshape(-1, 3),
                             lab[:, -b:].reshape(-1, 3)])
    away = np.clip(np.linalg.norm(lab - np.median(border, axis=0), axis=2), 0, 255).astype(np.uint8)
    level, _ = cv2.threshold(away, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
    return _closed((away > max(12, min(level, 40))).astype(np.uint8), 9)


def _closed(mask, n: int):
    """Holes and gaps up to `n` pixels filled, without pulling the shape out to the picture's edge."""
    cv2, np = _cv()
    wide = cv2.copyMakeBorder(mask, n, n, n, n, cv2.BORDER_CONSTANT, value=0)
    return cv2.morphologyEx(wide, cv2.MORPH_CLOSE, np.ones((n, n), np.uint8))[n:-n, n:-n]


def _meet(one, two):
    """Where two lines (a, b, c), a x + b y = c, cross; None when they hardly do."""
    (a1, b1, c1), (a2, b2, c2) = one, two
    det = a1 * b2 - a2 * b1
    return None if abs(det) < 0.5 else ((c1 * b2 - c2 * b1) / det, (a1 * c2 - a2 * c1) / det)


def _quad(mask):
    """About where the four corners of the mask's largest shape are; None when it is not four-sided.

    The hull bridges what covers an edge, a connector or a finger; its short
    edges are cut corners, so the four longest are taken to where they meet.
    """
    cv2, np = _cv()
    h, w = mask.shape
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_NONE)
    if not contours:
        return None
    hull = cv2.convexHull(max(contours, key=cv2.contourArea))
    area = cv2.contourArea(hull)
    x, y, cw, ch = cv2.boundingRect(hull)
    if area < 0.05 * w * h or min(x, y) < 2 or x + cw > w - 2 or y + ch > h - 2:
        return None  # too small, or cut by the picture's edge
    poly = cv2.approxPolyDP(hull, 0.008 * cv2.arcLength(hull, True), True).reshape(-1, 2).astype(np.float64)
    if len(poly) < 4:
        return None
    ends = np.roll(poly, -1, axis=0)
    longest = sorted(np.argsort(-np.linalg.norm(ends - poly, axis=1))[:4])
    return _corners([(poly[k], ends[k]) for k in longest], area)


def _corners(edges, area: float):
    """Where four edges, each a pair of points, meet in turn; None unless that covers about `area`."""
    cv2, np = _cv()
    lines = [(q[1] - p[1], p[0] - q[0], (q[1] - p[1]) * p[0] + (p[0] - q[0]) * p[1]) for p, q in edges]
    lines = [np.array(v) / math.hypot(v[0], v[1]) for v in lines]
    corners = [_meet(lines[k - 1], lines[k]) for k in range(4)]
    if any(c is None for c in corners):
        return None
    quad = _ordered(corners)
    return quad if 0.92 < area / max(cv2.contourArea(quad.astype(np.float32)), 1) < 1.06 else None


def _on_the_edges(img, mask, quad):
    """`quad` moved onto the edges seen in the picture; None when one of them cannot be seen.

    Glare and shadow change the board's colour, not where it ends. Beside each
    side the straight line is looked for that has the sharpest change across
    it and no board beyond it. It must show near both ends of the side: a
    connector covers the middle, but a hidden corner leaves nothing to find.
    """
    cv2, np = _cv()
    lab = cv2.cvtColor(cv2.GaussianBlur(img, (3, 3), 0), cv2.COLOR_BGR2LAB).astype(np.float32)
    area = cv2.contourArea(quad.astype(np.float32))
    reach = max(8, round(0.03 * math.sqrt(area)))
    n, span = 150, np.arange(-reach, reach + 1)
    at = np.linspace(0.03, 0.97, n)
    edges = []
    for p, q in zip(quad, np.roll(quad, -1, axis=0)):
        d = (q - p) / np.linalg.norm(q - p)
        out = np.array([d[1], -d[0]])  # the corners go clockwise, so this points off the board
        across = np.arange(-reach - 4, reach + 5)
        xy = (p + at[:, None, None] * (q - p) + across[None, :, None] * out).astype(np.float32)
        strip = cv2.remap(lab, xy[..., 0], xy[..., 1], cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        board = cv2.remap(mask, xy[..., 0], xy[..., 1], cv2.INTER_NEAREST, borderMode=cv2.BORDER_CONSTANT)
        change = np.linalg.norm(strip[:, 6:-2] - strip[:, 2:-6], axis=2)  # over 4 pixels, centred on `span`
        beyond = np.maximum.accumulate(board[:, :7:-1], axis=1)[:, ::-1]  # is there still board further out?
        change = np.where(beyond > 0, 0, np.minimum(change, 40))
        # every line from an offset at one end to an offset at the other
        a, b = np.meshgrid(span, span, indexing="ij")
        along = np.round(a[..., None] * (1 - at) + b[..., None] * at).astype(int) + reach
        found = change[np.arange(n), along]
        seen = found > 12
        near = np.minimum(seen[..., : n // 6].mean(axis=2), seen[..., -(n // 6):].mean(axis=2))
        score = np.where((near >= 0.5) & (seen.mean(axis=2) >= 0.18), found.sum(axis=2), 0)
        k = np.unravel_index(int(score.argmax()), score.shape)
        if not score[k]:
            return None
        edges.append((p + a[k] * out, q + b[k] * out))
    return _corners(edges, area)


# --- one face ------------------------------------------------------------------------


def _edges(quad) -> list[float]:
    """Top, right, bottom and left edges, in the photo's pixels."""
    return [math.dist(quad[i], quad[(i + 1) % 4]) for i in range(4)]


def _tilt(quad) -> float:
    """The longest an edge looks against the one opposite."""
    top, right, bottom, left = _edges(quad)
    return max(max(top, bottom) / min(top, bottom), max(left, right) / min(left, right))


def _fits(quad, size) -> bool:
    """Do corners that were found have the proportions of a board of that size, either way up?"""
    top, right, bottom, left = _edges(quad)
    if not size or _tilt(quad) > TILT[0]:
        return True  # nothing to compare; or a tilted photo, refused as such later
    return abs(abs(math.log((top + bottom) / (left + right))) - abs(math.log(size[0] / size[1]))) < 0.15


def _map(m, points) -> list[list[float]]:
    cv2, np = _cv()
    return cv2.perspectiveTransform(np.float64([points]), m)[0].tolist()


class _Face:
    """A photo with its perspective removed. `to_mm` takes a photo's pixel to mm from the board's corner."""

    def __init__(self, name: str, img, quad, how: str, size, scale):
        cv2, np = _cv()
        self.name, self.quad, self.how = name, quad, how
        self.notes: list[str] = []
        top, right, bottom, left = _edges(quad)
        wide, high = (top + bottom) / 2, (left + right) / 2
        self.tilt = _tilt(quad)
        unit = np.float64([[0, 0], [1, 0], [1, 1], [0, 1]])

        def square(w, h):
            return cv2.getPerspectiveTransform(np.float32(quad), np.float32(unit * [w, h]))
        if size:
            shown, asked = math.log(wide / high), math.log(size[0] / size[1])
            off, swapped = abs(shown - asked), abs(shown + asked)
            if swapped + 0.1 < off:
                raise ToolInputError(f"board_size_mm {size[0]:g} x {size[1]:g} does not fit the {name} photo, where "
                                     f"the board is {'wider than high' if wide > high else 'higher than wide'}.",
                                     remedy="Give [width, height] as the front photo shows the board.")
            if off > 0.15:
                self.notes.append(f"{name}: the board's proportions in the photo do not match its size: check the "
                                  "corners and board_size_mm")
        if scale:
            a, b = _map(square(wide, high), scale["points"])
            mm = scale["length_mm"] / max(math.dist(a, b), 1e-9)
            measured = (wide * mm, high * mm)
            if size and abs(math.log(measured[0] / size[0])) > 0.05:
                self.notes.append(f"{name}: the scale points make the board {measured[0]:.1f} mm wide, not {size[0]:g}")
            size = size or measured
        self.size = (round(float(size[0]), 2), round(float(size[1]), 2))
        self.to_mm = square(*self.size)
        self.k = min((wide / self.size[0] + high / self.size[1]) / 2, MAX_PX / (max(self.size) + 2 * MARGIN_MM))
        self.photo_px_per_mm = (wide / self.size[0] + high / self.size[1]) / 2
        self.shape = tuple(round((s + 2 * MARGIN_MM) * self.k) for s in self.size)
        place = np.float64([[self.k, 0, MARGIN_MM * self.k], [0, self.k, MARGIN_MM * self.k], [0, 0, 1]])
        self.img = cv2.warpPerspective(img, place @ self.to_mm, self.shape, flags=cv2.INTER_CUBIC,
                                       borderMode=cv2.BORDER_REPLICATE)

    def quality(self) -> tuple[dict, list[dict], list[str]]:
        """(measurements, reasons to refuse the photo, warnings)."""
        cv2, np = _cv()
        m = round(MARGIN_MM * self.k)
        board = self.img[m:-m, m:-m]
        gray = cv2.cvtColor(board, cv2.COLOR_BGR2GRAY)
        f = min(1.0, BLUR_PX_PER_MM / self.k)
        blur = _blur_px(cv2.resize(gray, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)) / (self.k * f)
        glare = float(np.mean(board.min(axis=2) >= 250))
        values = {"blur_mm": round(min(blur, 9.99), 3), "glare": round(glare, 3), "tilt": round(self.tilt, 2),
                  "px_per_mm": round(self.photo_px_per_mm, 1)}
        checks = [
            ("blurred", blur, BLUR_MM, f"details are smeared over {values['blur_mm']} mm: hold the phone still, lock "
                                       "the focus, use more light"),
            ("glare", glare, GLARE, f"{glare:.0%} of the board is burnt out: use diffuse light from two sides, no "
                                    "flash"),
            ("tilted", self.tilt, TILT, f"one edge looks {self.tilt:.2f} times the opposite one: hold the lens square "
                                        "above the board"),
            ("resolution", -self.photo_px_per_mm, [-v for v in PX_PER_MM],
             f"only {values['px_per_mm']} pixels per mm: fill the frame with the board, or use more resolution"),
        ]
        refused = [{"face": self.name, "reason": r, "message": text} for r, v, (no, _), text in checks if v > no]
        warned = [f"{self.name}: {r}: {text}" for r, v, (no, warn), text in checks if no >= v > warn]
        return values, refused, warned

    def crop(self, box):
        """The picture of a box in mm, kept inside it, and the box really cut."""
        x0, y0 = (max(0, round((v + MARGIN_MM) * self.k)) for v in box[:2])
        x1, y1 = (min(s, round((v + MARGIN_MM) * self.k)) for v, s in zip(box[2:], self.shape))
        if x1 - x0 < 8 or y1 - y0 < 8:
            return None, None
        cut = [round(v / self.k - MARGIN_MM, 3) for v in (x0, y0, x1, y1)]
        return self.img[y0:y1, x0:x1], cut


def _blur_px(gray) -> float:
    """The blur of a picture's sharpest edges, as a Gaussian's sigma in pixels.

    An edge of height h blurred by sigma is steepest at h / (sigma * sqrt(2 pi)),
    so its height over its slope gives sigma, however many edges there are.
    """
    cv2, np = _cv()
    g = gray.astype(np.float32)
    slope = np.hypot(cv2.Sobel(g, cv2.CV_32F, 1, 0), cv2.Sobel(g, cv2.CV_32F, 0, 1)) / 8
    around = np.ones((15, 15), np.uint8)
    height = cv2.dilate(g, around) - cv2.erode(g, around)
    edges = (slope >= np.percentile(slope, 99.7)) & (height > 8)
    if not edges.any():
        return math.inf  # nothing to read on it
    return float(np.median(height[edges] / slope[edges])) / math.sqrt(2 * math.pi)


# --- the two faces together ----------------------------------------------------------


def _flip(name: str, front: tuple, back: tuple):
    """2x3 matrix from the back's mm to the front's, for a board turned over that way; None if its size disagrees."""
    _, np = _cv()
    r = np.float64(FLIPS[name])
    size = np.abs(r @ back)
    if np.any(np.abs(np.log(size / np.float64(front))) > 0.1):
        return None
    corner = np.minimum(r @ np.float64([[0, back[0]], [0, back[1]]]), 0).sum(axis=1)
    return np.hstack([r * (np.float64(front) / size)[:, None], (-corner * np.float64(front) / size)[:, None]])


def _align(front: _Face, back: _Face, marks: dict) -> tuple[dict, object, list[str]]:
    _, np = _cv()
    options = {n: m for n in FLIPS if (m := _flip(n, front.size, back.size)) is not None}
    if not options:
        return {}, None, [f"the back measures {back.size[0]:g} x {back.size[1]:g} mm and the front {front.size[0]:g} x "
                          f"{front.size[1]:g}: the faces were not lined up; check corners and scale"]
    shared = sorted(set(marks["front"]) & set(marks["back"]))
    if not shared:
        name = next(iter(options))
        return ({"by": "assumed", "flip": name}, options[name],
                [f"no landmarks shared by the two faces: the back is taken as turned over {name}; check a hole on "
                 "back-through-front.png, or give landmarks"])
    f = np.float64(_map(front.to_mm, [marks["front"][n] for n in shared]))
    b = np.float64(_map(back.to_mm, [marks["back"][n] for n in shared]))

    def error(m, shift=0.0) -> float:
        return float(np.sqrt(np.mean(np.sum((b @ m[:, :2].T + m[:, 2] + shift - f) ** 2, axis=1))))
    ranked = sorted(options, key=lambda n: error(options[n]))
    name, m = ranked[0], options[ranked[0]].copy()
    notes = []
    if len(ranked) > 1 and error(options[ranked[1]]) - error(m) < 1:
        notes.append(f"the landmarks fit {ranked[0]} and {ranked[1]} alike: add one away from the board's middle")
    shift = (f - (b @ m[:, :2].T + m[:, 2])).mean(axis=0)
    if len(shared) > 1 and error(m, shift) <= 1:
        m[:, 2] += shift
    residual = error(m)
    if residual > 1:
        notes.append(f"the landmarks of the two faces miss each other by {residual:.1f} mm: check their positions "
                     "and names")
    return {"by": "landmarks", "flip": name, "landmarks": shared, "residual_mm": round(residual, 2)}, m, notes


def _box_through(m, box) -> list[float]:
    _, np = _cv()
    p = np.float64([box[:2], box[2:]]) @ m[:, :2].T + m[:, 2]
    return [round(float(v), 2) for v in (*p.min(axis=0), *p.max(axis=0))]


# --- tiles ---------------------------------------------------------------------------


def _spans(length: float, tile: float) -> list[tuple[float, float]]:
    """Equal spans no longer than `tile` over the board and its margin, each overlapping the next."""
    lo, whole = -MARGIN_MM, length + 2 * MARGIN_MM
    if whole <= tile:
        return [(lo, lo + whole)]
    n = math.ceil((whole - tile * OVERLAP) / (tile * (1 - OVERLAP)))
    step = (whole - tile) / (n - 1)
    return [(lo + i * step, lo + i * step + tile) for i in range(n)]


def _tiles(face: _Face, to_front, parts: list[dict]):
    """(name, picture, entry) for each tile: a grid over the face, then one for each placed part."""
    _, np = _cv()
    tile = (TILE_PX - 2) / face.k
    boxes = [(f"{face.name}-r{r}c{c}", (x0, y0, x1, y1), None)
             for r, (y0, y1) in enumerate(_spans(face.size[1], tile), 1)
             for c, (x0, x1) in enumerate(_spans(face.size[0], tile), 1)]
    half = min(PART_TILE_MM, tile) / 2
    for p in parts:
        at = np.float64(p["position_mm"])
        if face.name == "back":
            at = np.linalg.solve(to_front[:, :2], at - to_front[:, 2])
        boxes.append((f"{face.name}-{p['ref']}", (at[0] - half, at[1] - half, at[0] + half, at[1] + half), p["ref"]))
    for name, box, ref in boxes:
        img, cut = face.crop(box)
        if img is None:
            continue
        entry = {"face": face.name, "box_mm": cut, "mm_per_px": round(1 / face.k, 5)}
        if ref:
            entry["ref"] = ref
        if face.name == "front":
            entry["front_box_mm"] = cut
        elif to_front is not None:
            entry["front_box_mm"] = _box_through(to_front, cut)
        yield name, img, entry


# --- the tool ------------------------------------------------------------------------


def _png(path: Path, img) -> None:
    cv2, _ = _cv()
    _write_atomic(path, cv2.imencode(".png", img)[1].tobytes())


def _scale_of(face: str, given: dict, length_mm, recorded):
    if face in given:
        if not isinstance(length_mm, (int, float)) or not length_mm > 0:
            raise ToolInputError("scale_points need length_mm, the distance between them in millimetres.")
        return {"points": _points(given[face], 2, f"scale_points of the {face}"), "length_mm": float(length_mm)}
    return recorded


def prepare(sources: list[str], output_dir: str | None = None, board_size_mm: list[float] | None = None,
            scale_points: dict | None = None, length_mm: float | None = None, corners: dict | None = None,
            landmarks: dict | None = None, path: str | None = None, force: bool = False,
            overwrite: bool = False) -> tuple[dict, list[bytes]]:
    """Returns the report and a reduced JPEG of each face."""
    cv2, np = _cv()
    found = _sources([sources] if isinstance(sources, str) else list(sources))
    for name, value in (("scale_points", scale_points), ("corners", corners), ("landmarks", landmarks)):
        if value is not None and (not isinstance(value, dict) or set(value) - set(found)):
            raise ToolInputError(f"{name} go by face: {{\"front\": ..., \"back\": ...}}, for the faces given.")
    if board_size_mm is not None and not (len(board_size_mm) == 2 and all(
            isinstance(v, (int, float)) and math.isfinite(v) and v > 0 for v in board_size_mm)):
        raise ToolInputError("board_size_mm must be [width, height] in millimetres.")
    folder = Path(output_dir).expanduser().resolve() if output_dir else \
        next(iter(found.values()))["path"].parent / "prepared"
    if folder.exists() and any(folder.iterdir()) and not overwrite:
        raise ToolInputError(f"{folder} is not empty.", remedy="Pass overwrite=True, or another output_dir.")
    parts = []
    if path:
        parts = [p for p in board_model._open(path)[1]["parts"] if p.get("position_mm")]

    photos, quads, lost = {}, {}, []
    for face, src in found.items():
        photos[face] = _load(src["path"])
        if corners and face in corners:
            quads[face] = _ordered(_points(corners[face], 4, f"corners of the {face}")), "given"
        elif (quad := find_corners(photos[face])) is not None and _fits(quad, board_size_mm):
            quads[face] = quad, "detected"
        else:
            lost.append(face)
    if lost:
        shots = [_jpeg(photos[f]) for f in lost]
        return {"saved": False, "needs_corners": {
            "faces": lost, "photo_size_px": {f: [photos[f].shape[1], photos[f].shape[0]] for f in lost},
            "preview_size_px": {f: list(size) for f, (_, size) in zip(lost, shots)},
            "how": "The board's corners could not be found with certainty. Find its four corners on the picture, scale "
                   "them from preview_size_px to photo_size_px and call again with corners={face: [[x, y], ...]}."}}, \
            [data for data, _ in shots]

    faces: dict[str, _Face] = {}
    marks: dict[str, dict] = {}
    scales = {f: _scale_of(f, scale_points or {}, length_mm, src["scale"]) for f, src in found.items()}
    # a face with a scale of its own first: the other may need its size
    for face in sorted(found, key=lambda f: (scales[f] is None, FACES.index(f))):
        src, scale, size = found[face], scales[face], board_size_mm
        if size is None and scale is None and faces:
            # the other face of the same board: that one's size, turned if the photo is
            top, right, bottom, left = _edges(quads[face][0])
            size = next(iter(faces.values())).size
            size = size if (top + bottom > left + right) == (size[0] > size[1]) else size[::-1]
        if size is None and scale is None:
            raise ToolInputError("The scale is not known: it takes board_size_mm, or scale_points and length_mm.",
                                 remedy="Pass board_size_mm [width, height] of the board in millimetres.")
        if face == "back" and board_size_mm is not None:
            top, right, bottom, left = _edges(quads[face][0])
            turned = (top + bottom > left + right) != (size[0] > size[1])
            size = size[::-1] if turned else size
        faces[face] = _Face(face, photos[face], *quads[face], size, scale)
        h, w = photos[face].shape[:2]
        given = (landmarks or {}).get(face)
        marks[face] = named_points(given, (w, h)) if given is not None else src["landmarks"]

    faces = {f: faces[f] for f in found}
    out: dict = {"saved": False, "folder": str(folder), "faces": {}, "warnings": [], "rejected": []}
    for name, face in faces.items():
        values, refused, warned = face.quality()
        out["faces"][name] = {"source": str(found[name]["path"]), "size_mm": list(face.size), "quality": values,
                              "corners": {"how": face.how, "px": [[round(float(v), 1) for v in p] for p in face.quad]}}
        out["warnings"] += face.notes + warned
        if force:
            out["warnings"] += [f"{r['face']}: {r['reason']}: {r['message']}" for r in refused]
        else:
            out["rejected"] += refused
    pictures = [_jpeg(f.img)[0] for f in faces.values()]
    if out["rejected"]:
        out["next"] = ("Take the pictures again as the messages say; force=True uses them as they are. Nothing was "
                       "written.")
        return out, pictures
    del out["rejected"]

    to_front = None
    if "back" in faces:
        out["alignment"], to_front, notes = _align(faces["front"], faces["back"], marks)
        out["warnings"] += notes
        out["alignment"]["to_front_mm"] = [[round(float(v), 6) for v in row] for row in to_front]
    (folder / "tiles").mkdir(parents=True, exist_ok=True)
    for old in (folder / "tiles").glob("*.png"):
        if old.name.startswith(("front-", "back-")):
            old.unlink()
    out["tiles"] = []
    for name, face in faces.items():
        file = folder / f"{name}.png"
        _png(file, face.img)
        out["faces"][name].update(file=str(file), mm_per_px=round(1 / face.k, 5),
                                  origin_px=[round(MARGIN_MM * face.k, 1)] * 2)
        placed = name == "front" or to_front is not None
        own = [p for p in parts if placed and (p.get("side") or "front") == name]
        for title, img, entry in _tiles(face, to_front, own):
            tile = folder / "tiles" / f"{title}.png"
            _png(tile, img)
            out["tiles"].append({"file": str(tile), **entry})
    through = folder / "back-through-front.png"
    if to_front is not None:
        front, back = faces["front"], faces["back"]

        def place(k):
            return np.float64([[k, 0, MARGIN_MM * k], [0, k, MARGIN_MM * k], [0, 0, 1]])
        m = place(front.k) @ np.vstack([to_front, [0, 0, 1]]) @ np.linalg.inv(place(back.k))
        _png(through, cv2.warpPerspective(back.img, m, front.shape, flags=cv2.INTER_AREA))
        out["alignment"]["back_through_front"] = str(through)
    else:
        through.unlink(missing_ok=True)
    out["needs_reading"] = {
        "how": HOW, "shape": {k: board_model.SHAPE[k] for k in ("parts", "connections")},
        "board": {"board": {"outline_mm": list(faces["front"].size),
                            "scale_mm_per_px": {f"{n}.png": round(1 / f.k, 5) for n, f in faces.items()}}}}
    out["saved"] = True
    out["limits"] = ["Lens distortion is not removed: near the edges positions can be off by a few tenths of a mm.",
                     "Tall parts lean away from the picture's centre: their tops are not above their pads."]
    _write_atomic(folder / "board_photos.json", (json.dumps(out, indent=2, ensure_ascii=False) + "\n").encode("utf-8"))
    return out, pictures
