"""Compare photos of an assembled board with its KiCad design: parts missing, moved or turned.

The design says where every part's pads and body are. On the photo, prepared by
prepare_board_photos, the body of a fitted part hides the solder mask between its
pads; where a part is missing the mask shows there. A part's body is then searched
for near its place: shifted or turned, it covers the mask somewhere else. What
cannot be told from colour, such as a diode fitted the wrong way round, is cut out
side by side with KiCad's own 3D picture of the design for whoever looks at it.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from . import pcb_file
from .board_photos import _cv, _Face, find_corners
from .board_tracks import _print
from .errors import ToolInputError

PX = 20                     # analysis pixels per mm
PAD_MARGIN_MM = 0.15        # solder spreads this far beyond a pad
FITTED, MISSING = 0.55, 0.25   # share of a body's free area that is not solder mask
SHIFT_MM = (0.3, 0.9)       # moved beyond this: SMD, through-hole (tall parts lean in a photo)
TURN_AREA_MM2 = 4           # smaller bodies show too few edges to tell their angle
COPPER_HUES = (8, 24)       # OpenCV hues of copper and gold
TURN_DEG = 12              # through-hole parts lean too much to tell
SEARCH_MM = 1.2
EDGE_MM = 6.0
BETTER = 0.15               # a place elsewhere must fit this much better than the one designed
CELL_PX, PER_SHEET, SHEETS = 240, 20, 3
POLARISED = ("D", "LED", "CP", "U", "IC", "Q", "BT", "J", "P", "CN", "SW", "Y", "X", "T", "K", "RN")
SKIP = ("TP", "H", "MH", "FID", "G", "LOGO", "REF**", "#")
MAPS = {  # board mm (x, y) of a W x H board -> picture mm, as 2x3 matrices
    "as designed": lambda w, h: [[1, 0, 0], [0, 1, 0]],
    "turned half round": lambda w, h: [[-1, 0, w], [0, -1, h]],
    "turned a quarter clockwise": lambda w, h: [[0, -1, h], [1, 0, 0]],
    "turned a quarter anticlockwise": lambda w, h: [[0, 1, 0], [-1, 0, w]],
}
FLIPS = {  # for the back, seen from below
    "turned over left-right": lambda w, h: [[-1, 0, w], [0, 1, 0]],
    "turned over top-bottom": lambda w, h: [[1, 0, 0], [0, -1, h]],
    "turned over, a quarter": lambda w, h: [[0, 1, 0], [1, 0, 0]],
    "turned over, three quarters": lambda w, h: [[0, -1, h], [-1, 0, w]],
}


# --- the design ----------------------------------------------------------------------


def _ring(pcbnew, polyset) -> list[list[float]]:
    pts = []
    for i in range(polyset.OutlineCount()):
        ring = polyset.Outline(i)
        pts += [[ring.CPoint(k).x / 1e6, ring.CPoint(k).y / 1e6] for k in range(ring.PointCount())]
    return pts


def design(path: str) -> dict:
    """Outline size and, for every part, its pads and body as polygons in mm from the board's top-left corner."""
    pcbnew = pcb_file._pcbnew()
    with pcb_file._LOCK:
        board = pcb_file.load(path)
        box = board.GetBoardEdgesBoundingBox()
        if box.GetWidth() <= 0:
            raise ToolInputError("The board has no outline on Edge.Cuts.", remedy="Draw the board's outline first.")
        x0, y0 = box.GetX() / 1e6, box.GetY() / 1e6
        size = [box.GetWidth() / 1e6, box.GetHeight() / 1e6]
        parts = []
        for fp in board.GetFootprints():
            ref = str(fp.GetReference())
            if not ref or ref.upper().startswith(SKIP) or not len(fp.Pads()):
                continue
            back = fp.IsFlipped()
            copper, fab, yard = ((pcbnew.B_Cu, pcbnew.B_Fab, pcbnew.B_CrtYd) if back else
                                 (pcbnew.F_Cu, pcbnew.F_Fab, pcbnew.F_CrtYd))
            pads = []
            for pad in fp.Pads():
                if pad.IsOnLayer(copper):
                    ps = pcbnew.SHAPE_POLY_SET()
                    pad.TransformShapeToPolygon(ps, copper, 0, 5000, pcbnew.ERROR_INSIDE)
                    pads.append({"number": str(pad.GetNumber()), "net": str(pad.GetNetname()),
                                 "poly": _ring(pcbnew, ps),
                                 "hole": pad.GetAttribute() in (pcbnew.PAD_ATTRIB_PTH, pcbnew.PAD_ATTRIB_NPTH)})
            body = []
            for item in fp.GraphicalItems():
                if item.GetLayer() == fab and isinstance(item, pcbnew.PCB_SHAPE):
                    ps = pcbnew.SHAPE_POLY_SET()
                    item.TransformShapeToPolygon(ps, fab, 0, 5000, pcbnew.ERROR_INSIDE)
                    body += _ring(pcbnew, ps)
            if not body:
                fp.BuildCourtyardCaches()
                body = _ring(pcbnew, fp.GetCourtyard(yard))
            if not pads:
                continue
            shift = [[x - x0, y - y0] for x, y in body]
            parts.append({"ref": ref, "value": str(fp.GetValue()), "side": "back" if back else "front",
                          "at": [fp.GetPosition().x / 1e6 - x0, fp.GetPosition().y / 1e6 - y0],
                          "angle": fp.GetOrientationDegrees(), "body": shift,
                          "footprint": str(fp.GetFPID().GetLibItemName()),
                          "through_hole": any(p["hole"] for p in pads),
                          "dnp": bool(fp.IsDNP()) if hasattr(fp, "IsDNP") else False,
                          "pads": [{**p, "poly": [[x - x0, y - y0] for x, y in p["poly"]]} for p in pads]})
    return {"size": size, "parts": parts}


def _local_box(part) -> tuple[list[float], list[float]]:
    """The body as a rectangle in the part's own frame: [x0, y0, x1, y1] around its position, and that frame."""
    _, np = _cv()
    a = math.radians(part["angle"])
    # KiCad turns anticlockwise on screen with y down: a point at local (u, v) lies at R(-a) (u, v)
    ux, uy = math.cos(a), -math.sin(a)
    vx, vy = math.sin(a), math.cos(a)
    if part["side"] == "back":
        ux, uy = -ux, -uy
    pts = np.array(part["body"] or [p for pad in part["pads"] for p in pad["poly"]]) - part["at"]
    u, v = pts @ [ux, uy], pts @ [vx, vy]
    box = [u.min(), v.min(), u.max(), v.max()]
    return [float(b) for b in box], [ux, uy, vx, vy]


# --- the photos ----------------------------------------------------------------------


def _mask(img, board=None):
    """Where the picture shows solder mask: the board's own colour, light or in shadow. None if it has no colour.

    `board` is (x0, y0, x1, y1), the board's own pixels: its colour is taken from there, not from the table
    it lies on, which in a photo can be as large and as coloured as the board.
    """
    cv2, np = _cv()
    hue, sat, val = cv2.split(cv2.cvtColor(cv2.GaussianBlur(img, (3, 3), 0), cv2.COLOR_BGR2HSV))
    strong = (sat > 60) & (val > 25)
    if board is not None:
        x0, y0, x1, y1 = (int(v) for v in board)
        own = np.zeros(strong.shape, bool)
        own[max(0, y0):max(0, y1), max(0, x0):max(0, x1)] = True
        if own.any():
            strong &= own
    if strong.mean() < 0.2 * (1 if board is None else own.mean()):
        return None
    counts = np.convolve(np.bincount(hue[strong], minlength=180), np.ones(9), "same")
    # copper, gold and a wooden table are orange: a mask of that colour is rare, so it wins only when nothing else
    # is anywhere near as common
    other = counts.copy()
    other[COPPER_HUES[0]:COPPER_HUES[1] + 1] = 0
    main = int(other.argmax() if other.max() >= .25 * counts.max() else counts.argmax())
    near = np.minimum(np.abs(hue.astype(int) - main), 180 - np.abs(hue.astype(int) - main)) <= 14
    # a black body seen through a green cast is dark: the mask is at least half as light as most of it
    return near & (sat > 0.45 * np.median(sat[strong & near])) & (val > max(12, .45 * np.median(val[strong & near])))


class _Picture:
    """A prepared face at PX pixels per mm, with where the mask shows and where print hides it."""

    def __init__(self, img, mm_per_px: float, origin_px: list[float], size: list[float]):
        cv2, np = _cv()
        f = PX * mm_per_px
        img = cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA if f < 1 else cv2.INTER_CUBIC)
        edge = int(EDGE_MM * PX)     # room around, so that a part by the edge can be searched for too
        self.img = cv2.copyMakeBorder(img, edge, edge, edge, edge, cv2.BORDER_REPLICATE)
        self.origin = np.array(origin_px) * f + edge
        self.size = size
        inner = np.concatenate([self.origin + PX, self.origin + (np.array(size) - 1) * PX])
        mask = _mask(self.img, inner)
        if mask is None:
            raise ToolInputError("The photo shows no coloured solder mask, so missing parts cannot be told apart.",
                                 remedy="This check needs a green, blue or red board; on black or white ones look "
                                        "at the sheets instead.")
        self.mask = mask
        self.ink = _print(self.img, PX)
        self.ink[:edge], self.ink[-edge:], self.ink[:, :edge], self.ink[:, -edge:] = True, True, True, True

    def px(self, points_mm):
        _, np = _cv()
        return np.asarray(points_mm, float) * PX + self.origin


def _load(folder: Path, report: dict, face: str):
    cv2, np = _cv()
    info = report["faces"].get(face)
    if not info:
        return None
    file = folder / f"{face}.png"
    data = np.fromfile(file, np.uint8) if file.is_file() else np.zeros(0, np.uint8)
    img = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
    if img is None:
        raise ToolInputError(f"{file} cannot be read.", remedy="Run prepare_board_photos again.")
    return _Picture(img, info["mm_per_px"], info["origin_px"], info["size_mm"])


def _fill(shape, polys_px, grow_px: float = 0.0):
    cv2, np = _cv()
    m = np.zeros(shape, np.uint8)
    for p in polys_px:
        if len(p) >= 3:
            cv2.fillPoly(m, [np.round(p).astype(np.int32)], 1)
    if grow_px >= 1:
        k = int(2 * grow_px) | 1
        m = cv2.dilate(m, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
    return m > 0


def _apply(matrix, points):
    _, np = _cv()
    m = np.asarray(matrix, float)
    return np.asarray(points, float) @ m[:, :2].T + m[:, 2]


def _orient(pic: _Picture, parts: list[dict], size, back: bool) -> tuple[str, list, float, float]:
    """How the board lies in the picture: the way that puts most pads where the picture shows no mask."""
    _, np = _cv()
    options = FLIPS if back else MAPS
    scored = []
    for name, make in options.items():
        m = make(*size)
        corner = np.abs(_apply(m, [size]) - _apply(m, [[0, 0]]))[0]
        if np.any(np.abs(corner - pic.size) > 0.1 * np.array(pic.size) + 1):
            continue
        pads = _fill(pic.mask.shape, [pic.px(_apply(m, pad["poly"])) for p in parts for pad in p["pads"]])
        ring = _fill(pic.mask.shape, [pic.px(_apply(m, pad["poly"])) for p in parts for pad in p["pads"]],
                     .5 * PX) & ~pads
        if pads.any() and ring.any():
            scored.append(((~pic.mask[pads]).mean() - (~pic.mask[ring]).mean(), name, m))
    if not scored:
        raise ToolInputError(f"The photo shows a board of {pic.size[0]:g} x {pic.size[1]:g} mm, the design one of "
                             f"{size[0]:g} x {size[1]:g} mm.", remedy="Prepare the photos with board_size_mm as the "
                                                                       "design's outline.")
    scored.sort(key=lambda s: -s[0])
    best = scored[0]
    second = scored[1][0] if len(scored) > 1 else -1.0
    return best[1], best[2], float(best[0]), float(best[0] - second)


# --- judging one part ----------------------------------------------------------------


def _judge(pic: _Picture, part: dict, matrix, others) -> dict:
    """Fitted, missing, moved or turned, from where the photo shows the mask around the part's place."""
    cv2, np = _cv()
    box, (ux, uy, vx, vy) = _local_box(part)
    m = np.asarray(matrix, float)[:, :2]
    # the part's frame on the picture: its axes and centre in picture pixels
    centre = pic.px(_apply(matrix, [part["at"]]))[0]
    u, v = m @ [ux, uy], m @ [vx, vy]
    reach = min(SEARCH_MM + max(abs(b) for b in box) + 0.8, EDGE_MM)
    half = int(reach * PX) + 2
    x0, y0 = int(centre[0]) - half, int(centre[1]) - half
    h, w = pic.mask.shape
    if x0 < 0 or y0 < 0 or x0 + 2 * half >= w or y0 + 2 * half >= h:
        return {"verdict": "not_visible", "why": "outside the photo"}
    sl = (slice(y0, y0 + 2 * half + 1), slice(x0, x0 + 2 * half + 1))
    shape = (2 * half + 1, 2 * half + 1)
    offset = np.array([x0, y0])
    pads = _fill(shape, [pic.px(_apply(matrix, p["poly"])) - offset for p in part["pads"]], PAD_MARGIN_MM * PX)
    near = _fill(shape, [pic.px(_apply(matrix, q)) - offset for q in others], PAD_MARGIN_MM * PX)
    bare = (~pic.mask[sl]).astype(np.float32)
    known = (~pads & ~near & ~pic.ink[sl]).astype(np.float32)

    frame = np.float64([[u[0], v[0], centre[0] - x0], [u[1], v[1], centre[1] - y0]])
    corners = np.array([[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]])

    def body_score(dx, dy):
        """Share of the body's free area not mask, and that minus the share in a band around it, moved so."""
        pts = ((corners + [dx, dy]) * PX) @ frame[:, :2].T + frame[:, 2]
        inner = _fill(shape, [pts])
        band = _fill(shape, [pts], .5 * PX) & ~inner
        a, b = known[inner].sum(), known[band].sum()
        if a < 4:
            return None, 0.0
        inside = (bare * known)[inner].sum() / a
        return inside, inside - ((bare * known)[band].sum() / b if b >= 4 else 0.0)

    covered, here = body_score(0, 0)
    if covered is None:
        return {"verdict": "unsure", "why": "its pads take all its place: look at it"}
    out = {"covered": round(float(covered), 2)}
    if part.get("dnp"):
        fitted = covered >= FITTED
        return {**out, "verdict": "fitted_but_dnp" if fitted else "ok",
                **({"why": "the design says not to fit it"} if fitted else {})}
    if covered <= MISSING:
        return {**out, "verdict": "missing"}

    best = (here, 0.0, 0.0)
    for step, span, around in ((0.3, SEARCH_MM, (0.0, 0.0)), (0.1, 0.3, None)):
        cx, cy = around if around else best[1:]
        for dx in np.arange(-span, span + 1e-9, step) + cx:
            for dy in np.arange(-span, span + 1e-9, step) + cy:
                s = body_score(dx, dy)[1] - 0.02 * math.hypot(dx, dy)
                if s > best[0] + 1e-9:
                    best = (s, float(dx), float(dy))
    score, dx, dy = best
    allowed = SHIFT_MM[1 if part["through_hole"] else 0]
    turn = None if part["through_hole"] else _skew(pic, sl, pads, frame, corners)
    shift = np.array([[ux, vx], [uy, vy]]) @ [dx, dy]
    moved = score - here >= BETTER and math.hypot(dx, dy) > allowed
    if moved:
        out["shift_mm"] = [round(float(shift[0]), 2), round(float(shift[1]), 2)]
    if turn is not None and abs(turn) >= TURN_DEG:   # a turned body also fits better a little aside
        return {**out, "verdict": "turned", "turn_deg": turn}
    if moved:
        return {**out, "verdict": "moved"}
    if covered < FITTED:
        return {**out, "verdict": "unsure", "why": "the body covers only part of its place"}
    return {**out, "verdict": "ok"}


def _skew(pic: _Picture, sl, pads, frame, corners):
    """How far the body's edges are turned from the design's, in degrees within +-45; None if they cannot tell."""
    cv2, np = _cv()
    grey = cv2.cvtColor(pic.img[sl], cv2.COLOR_BGR2GRAY).astype(np.float32)
    gx, gy = cv2.Sobel(grey, cv2.CV_32F, 1, 0), cv2.Sobel(grey, cv2.CV_32F, 0, 1)
    ink = cv2.dilate(pic.ink[sl].astype(np.uint8), np.ones((5, 5), np.uint8)) > 0   # print edges are not the body's
    inner = _fill(grey.shape, [((corners * 1.15) * PX) @ frame[:, :2].T + frame[:, 2]]) & ~pads & ~ink
    if inner.sum() < TURN_AREA_MM2 * PX * PX:
        return None
    z = (gx + 1j * gy)[inner]
    power = np.abs(z) ** 2
    if power.sum() <= 0:
        return None
    four = (power * np.exp(4j * np.angle(z))).sum() / power.sum()
    if abs(four) < 0.25:
        return None
    # the strongest direction, not the mean: edges left at the design's angle would pull a mean towards 0
    axis = math.degrees(math.atan2(frame[1, 0], frame[0, 0]))
    rel = (np.degrees(np.angle(z)) - axis + 45) % 90 - 45
    hist = np.bincount(np.floor(rel + 45).astype(int) % 90, power, 90)
    smooth = np.convolve(np.tile(hist, 3), np.ones(9), "same")[90:180]
    if smooth[45] >= 0.7 * smooth.max():
        return 0         # edges as designed are about as strong: not turned (a part turned 25° shows about 0.45)
    peak = int(smooth.argmax()) - 45 + 0.5
    near = np.abs((rel - peak + 45) % 90 - 45) <= 4
    return round(peak + float(((rel - peak + 45) % 90 - 45)[near] @ power[near] / power[near].sum()))


# --- what to look at -----------------------------------------------------------------


def _polarised(part: dict) -> bool:
    ref = "".join(c for c in part["ref"] if c.isalpha()).upper()
    return len(part["pads"]) > 2 or ref in POLARISED


def _cell(pic: _Picture, part: dict, matrix, title: str):
    """The part as photographed, with its pads, body and pin 1 drawn as designed; beside it the 3D picture."""
    cv2, np = _cv()
    box, (ux, uy, vx, vy) = _local_box(part)
    r = max(box[2] - box[0], box[3] - box[1]) / 2 + 1.0
    m = np.asarray(matrix, float)[:, :2]
    u, v = m @ [ux, uy], m @ [vx, vy]
    centre = pic.px(_apply(matrix, [part["at"]]))[0]
    zoom = CELL_PX / (2 * r * PX)
    # picture pixel = centre + PX * (a u + b v), with (a, b) in mm of the part's frame around its middle
    mid = [(box[0] + box[2]) / 2, (box[1] + box[3]) / 2]
    to_pic = np.float64([[u[0] / zoom, v[0] / zoom, 0], [u[1] / zoom, v[1] / zoom, 0]])
    to_pic[:, 2] = centre + PX * (np.array(mid) @ np.array([u, v])) - to_pic[:, :2] @ [CELL_PX / 2, CELL_PX / 2]
    panes = [cv2.warpAffine(pic.img, to_pic, (CELL_PX, CELL_PX), flags=cv2.WARP_INVERSE_MAP | cv2.INTER_CUBIC,
                            borderMode=cv2.BORDER_REPLICATE)]
    back = np.linalg.inv(np.vstack([to_pic, [0, 0, 1]]))[:2]
    for p in part["pads"]:
        pts = _apply(back, pic.px(_apply(matrix, p["poly"])))
        cv2.polylines(panes[0], [np.round(pts).astype(np.int32)], True, (0, 220, 255), 1, cv2.LINE_AA)
    corners = np.array([[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]])
    pts = _apply(back, centre + PX * (corners @ np.array([u, v])))
    cv2.polylines(panes[0], [np.round(pts).astype(np.int32)], True, (255, 200, 0), 1, cv2.LINE_AA)
    first = next((p for p in part["pads"] if p["number"] in ("1", "A1", "A")), part["pads"][0])
    one = _apply(back, pic.px(_apply(matrix, [np.mean(first["poly"], axis=0)])))[0]
    cv2.circle(panes[0], tuple(int(c) for c in one), 5, (0, 0, 255), -1, cv2.LINE_AA)
    cell = panes[0]
    label = np.full((26, cell.shape[1], 3), 255, np.uint8)
    cv2.putText(label, title, (4, 18), cv2.FONT_HERSHEY_SIMPLEX, .5, (0, 0, 0), 1, cv2.LINE_AA)
    return np.vstack([label, cell])


def _sheets(cells: list) -> list[bytes]:
    cv2, np = _cv()
    out = []
    for i in range(0, len(cells), PER_SHEET):
        group = cells[i:i + PER_SHEET]
        w = max(c.shape[1] for c in group)
        cols = max(1, min(len(group), 1600 // (w + 6)))
        rows = []
        for j in range(0, len(group), cols):
            row = [np.pad(c, ((3, 3), (3, 3 + w - c.shape[1]), (0, 0)), constant_values=200) for c in group[j:j + cols]]
            row += [np.full_like(row[0], 200)] * (cols - len(row))
            rows.append(np.hstack(row))
        out.append(cv2.imencode(".jpg", np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes())
    return out


def _render(install, path: str, side: str, size):
    """KiCad's own 3D picture of one face, made square like a photo; None when it cannot be made."""
    cv2, np = _cv()
    from . import cli  # noqa: PLC0415
    try:
        out = cli.render_pcb(install, path, side="top" if side == "front" else "bottom", width=2400, height=1800,
                             quality="basic")["output_file"]
        img = cv2.imdecode(np.fromfile(out, np.uint8), cv2.IMREAD_COLOR)
    except Exception:  # noqa: BLE001 - the comparison is a help, not the check
        return None
    quad = find_corners(img) if img is not None else None
    if quad is None:
        return None
    face = _Face(side, img, quad, "detected", size, None)
    return _Picture(face.img, 1 / face.k, [3 * face.k] * 2, list(face.size))


def prepared(source: str) -> tuple[Path, dict]:
    """The folder of prepare_board_photos and its report."""
    folder = Path(source).expanduser().resolve()
    try:
        report = json.loads((folder / "board_photos.json").read_text(encoding="utf-8"))
        report["faces"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ToolInputError(f"{folder} holds no photos prepared by prepare_board_photos.",
                             remedy="Prepare the photos first, with board_size_mm as the design's outline.") from exc
    return folder, report


def judge_all(pic: _Picture, plan: dict, face: str, matrix) -> list[dict]:
    """The verdict on each part of one face: a row per part, in the order of the design."""
    rows = []
    mine = [p for p in plan["parts"] if p["side"] == face]
    for p in mine:
        others = [q["poly"] for o in mine if o is not p for q in o["pads"]]
        rows.append({"ref": p["ref"], "value": p["value"], "side": face, **_judge(pic, p, matrix, others)})
    return rows


def inspect(source: str, path: str, refs: list[str] | None = None, compare: bool = True,
            install=None) -> tuple[dict, list[bytes]]:
    folder, report = prepared(source)
    plan = design(path)
    out: dict = {"faces": {}, "parts": [], "warnings": []}
    cells = []
    drawn = False
    wanted = set(refs or [])
    for face in ("front", "back"):
        mine = [p for p in plan["parts"] if p["side"] == face]
        pic = _load(folder, report, face)
        if not mine:
            continue
        if pic is None:
            out["warnings"].append(f"no photo of the {face}: {len(mine)} parts there were not checked")
            for p in mine:
                out["parts"].append({"ref": p["ref"], "value": p["value"], "side": face, "verdict": "not_visible",
                                     "why": f"no photo of the {face}"})
            continue
        how, matrix, fit, margin = _orient(pic, mine, plan["size"], face == "back")
        out["faces"][face] = {"lies": how, "pad_contrast": round(fit, 2)}
        if margin < 0.05:
            out["warnings"].append(f"{face}: the way the board lies in the photo is uncertain ({how}?): check the "
                                   "sheets")
        render = _render(install, path, face, plan["size"]) if compare and install else None
        if render is not None:
            _, rmatrix, _, _ = _orient(render, mine, plan["size"], face == "back")
            drawn = True
        elif compare:
            out["warnings"].append(f"{face}: KiCad's 3D picture of the design could not be made, so the sheets show "
                                   "the photo alone")
        for p, row in zip(mine, judge_all(pic, plan, face, matrix)):
            v = row
            out["parts"].append(row)
            look = v["verdict"] not in ("ok",) or _polarised(p)
            if (wanted and p["ref"] in wanted) or (not wanted and look and v["verdict"] != "not_visible"):
                title = f"{p['ref']} {p['value']}: {v['verdict']}"
                cell = _cell(pic, p, matrix, title)
                if render is not None:
                    cell = _beside(cell, _cell(render, p, rmatrix, "as designed"))
                cells.append((0 if v["verdict"] != "ok" else 1, p["ref"], cell))
    cells.sort(key=lambda c: c[0])
    if len(cells) > PER_SHEET * SHEETS:
        out["more_sheets"] = [ref for _, ref, _ in cells[PER_SHEET * SHEETS:]]
        cells = cells[:PER_SHEET * SHEETS]
    counts: dict[str, int] = {}
    for r in out["parts"]:
        counts[r["verdict"]] = counts.get(r["verdict"], 0) + 1
    out["counts"] = counts
    out["to_check"] = [r["ref"] for r in out["parts"] if r["verdict"] not in ("ok",)]
    out["look"] = ("Each sheet shows a part as photographed (pads in yellow, body in blue, pin 1 red, as designed)"
                   + (" and, to its right, as KiCad draws the design" if drawn else "")
                   + ". Check on them what colour cannot tell: a diode, LED, capacitor or chip the wrong way round, "
                     "a wrong part, solder bridges.")
    out["limits"] = ["A photo shows bodies, not joints: solder under a part, and cold joints, are not seen.",
                     "Tall parts lean away from the picture's centre, so their shift is allowed more."]
    if "more_sheets" in out:
        out["look"] += " Pass the parts in more_sheets as refs to see them too."
    return out, _sheets([c for _, _, c in cells])


def _beside(a, b):
    _, np = _cv()
    return np.hstack([a, np.full((a.shape[0], 4, 3), 255, np.uint8), b])
