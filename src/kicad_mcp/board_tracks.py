"""Check a track read by eye on the prepared photos of a real board, and keep it as a guess.

Among parts, tracks cannot be found by themselves (board_nets does it on a face
without them): on a real board that joined neighbouring pins and none of those the
tester had joined. So the caller, who sees the pictures, reads the route in millimetres (view gives an
enlarged piece with a grid), and this module checks it: the copper must go on along
the whole route without crossing a gap, and a change of face needs a via seen in the
same place on both. What holds is saved as a hypothesis, never as a fact.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import board_model
from .board_photos import _cv
from .errors import ToolInputError

HALF_MM = 0.25           # copper may lie this far from the route given
SNAP_MM = 0.3            # and its ends this far from the points given: the ring, when the point is a via's hole
BESIDE_MM = (0.22, 0.38)  # where the gaps beside a 0.2 mm track are
HOLDS = 0.6              # weakest point of the copper, from 0 (as dark as the gaps) to 1 (as light as the tracks)
CONTRAST = 6             # grey levels between copper and gap, below which nothing can be told
HIDDEN_MM = 0.8          # of route whose sides are covered by print or glare
VIA_MM = 0.35            # a via from the point given
FACES_MM = 0.6           # the same via on the two faces; its neighbour can be 0.8 mm away
VIEW_PX = 1600
LIMITS = ["Only the copper is checked, not that the ends of a route are the pins named.",
          "Every connection saved is a hypothesis: measure it, least certain first (check_board_model)."]


# --- the prepared folder ---------------------------------------------------------------


def _report(source: str) -> tuple[Path, dict]:
    folder = Path(source).expanduser().resolve()
    try:
        report = json.loads((folder / "board_photos.json").read_text(encoding="utf-8"))
        faces = {n: {k: f[k] for k in ("mm_per_px", "origin_px", "size_mm")} for n, f in report["faces"].items()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ToolInputError(f"{folder} holds no photos prepared by prepare_board_photos.",
                             remedy="Pass its output folder.") from exc
    return folder, {"faces": faces, "to_front": (report.get("alignment") or {}).get("to_front_mm")}


class _Face:
    """A prepared picture, read at its own scale."""

    def __init__(self, folder: Path, report: dict, name: str):
        cv2, np = _cv()
        if name not in ("front", "back"):
            raise ToolInputError(f"There is no face {name!r}.", remedy="'face' is front or back.")
        if name not in report["faces"]:
            raise ToolInputError(f"The {name} was not prepared.", remedy="Prepare both faces together with "
                                                                         "prepare_board_photos.")
        info, self.name = report["faces"][name], name
        self.k, self.origin, self.size = 1 / info["mm_per_px"], info["origin_px"], info["size_mm"]
        file = folder / f"{name}.png"
        data = np.fromfile(file, np.uint8) if file.is_file() else np.zeros(0, np.uint8)
        self.img = cv2.imdecode(data, cv2.IMREAD_COLOR) if data.size else None
        if self.img is None:
            raise ToolInputError(f"{file} cannot be read.", remedy="Run prepare_board_photos again.")

    def px(self, points):
        _, np = _cv()
        return np.array(points, float) * self.k + self.origin

    def crop(self, points, around_mm: float):
        """The picture around some pixels, and the pixel its corner is at."""
        _, np = _cv()
        h, w = self.img.shape[:2]
        low = np.maximum(np.floor(points.min(0) - around_mm * self.k), 0).astype(int)
        high = np.minimum(np.ceil(points.max(0) + around_mm * self.k), [w, h]).astype(int)
        return self.img[low[1]:high[1], low[0]:high[0]], low


def _inside(face: _Face, x: float, y: float) -> bool:
    return 0 <= x <= face.size[0] and 0 <= y <= face.size[1]


# --- looking ---------------------------------------------------------------------------


FILTERS = ("contrast", "relief", "gaps", "colour")


def _filtered(f: _Face, look: str):
    """The face as a filter shows it: fine relief, the gaps beside tracks, or differences of colour."""
    cv2, np = _cv()
    if look == "relief":
        grey = f.img.max(axis=2).astype(np.float32)
        mean = cv2.GaussianBlur(grey, (0, 0), .35 * f.k)
        fine = cv2.GaussianBlur(grey, (0, 0), max(.5, .03 * f.k)) - mean
        spread = np.sqrt(cv2.GaussianBlur(fine * fine, (0, 0), .8 * f.k)) + 3
        out = 128 + 45 * fine / spread
    elif look == "gaps":
        from .board_nets import _bare, _gaps  # noqa: PLC0415
        bare = _bare(f, _print(f.img, f.k))
        found = list(_gaps(f.img, f.k, bare, bare.astype(np.float32)))
        out = 255 * np.clip(1 - np.maximum.reduce([g for _, g in found]), 0, 1)
    else:
        lab = cv2.cvtColor(f.img, cv2.COLOR_BGR2LAB).astype(np.float32)
        lab -= cv2.GaussianBlur(lab, (0, 0), 1.5 * f.k)
        out = np.stack([128 + 6 * lab[..., i] for i in (2, 1, 0)], axis=2)
    out = np.clip(out, 0, 255).astype(np.uint8)
    return out if out.ndim == 3 else cv2.cvtColor(out, cv2.COLOR_GRAY2BGR)


def view(source: str, face: str, box_mm: list[float], look: str = "contrast") -> tuple[dict, bytes]:
    """A piece of a face, enlarged, with more contrast and a grid in millimetres."""
    cv2, np = _cv()
    f = _Face(*_report(source), face)
    if not board_model._numbers(box_mm, 4) or box_mm[2] - box_mm[0] < 1 or box_mm[3] - box_mm[1] < 1:
        raise ToolInputError("box_mm must be [x0, y0, x1, y1], at least 1 mm each way.")
    if look not in FILTERS:
        raise ToolInputError(f"There is no filter {look!r}.", remedy=f"Use one of {', '.join(FILTERS)}.")
    x0, y0, x1, y1 = box_mm
    if x1 <= 0 or y1 <= 0 or x0 >= f.size[0] or y0 >= f.size[1]:
        raise ToolInputError(f"The box is outside the board, which is {f.size[0]} x {f.size[1]} mm.")
    zoom = min(VIEW_PX / max(x1 - x0, y1 - y0), 5 * f.k)     # view pixels per mm
    size = (round((x1 - x0) * zoom), round((y1 - y0) * zoom))
    a, (bx, by) = f.k / zoom, f.px([(x0, y0)])[0]
    m = np.float64([[a, 0, bx], [0, a, by]])
    img = cv2.warpAffine(f.img if look == "contrast" else _filtered(f, look), m, size, flags=cv2.WARP_INVERSE_MAP | cv2.INTER_CUBIC,
                         borderMode=cv2.BORDER_REPLICATE).astype(np.float32)
    if look != "contrast":
        img = np.clip(img, 0, 255).astype(np.uint8)
    small = None if look != "contrast" else cv2.resize(img, None, fx=.25, fy=.25, interpolation=cv2.INTER_AREA)
    if small is not None:
        mean = cv2.resize(cv2.GaussianBlur(small, (0, 0), max(1.0, .4 * zoom)), size)
        img = np.clip((img - mean) * 1.8 + 110, 0, 255).astype(np.uint8)
    step = next(s for s in (1, 2, 5, 10, 20, 50, 100, 1000) if s * zoom >= 45)
    ink = (0, 220, 255)
    for axis, (low, high) in enumerate(((x0, x1), (y0, y1))):
        for mm in range(int(np.ceil(low / step)) * step, int(np.floor(high)) + 1, step):
            at = round((mm - low) * zoom)
            cv2.line(img, *(((at, 0), (at, size[1])) if axis == 0 else ((0, at), (size[0], at))), ink, 1)
            where = (at + 3, 14) if axis == 0 else (3, at - 4)
            for colour, width in (((0, 0, 0), 3), ((255, 255, 255), 1)):
                cv2.putText(img, str(mm), where, cv2.FONT_HERSHEY_SIMPLEX, .5, colour, width, cv2.LINE_AA)
    jpeg = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()
    return {"face": face, "box_mm": list(box_mm), "grid_mm": step, "board_mm": list(f.size),
            "reading": "x grows to the right, y downwards, in mm of this face's own picture: use them as the "
                       "points of a route. Copper is the lighter green, the gaps beside a track the darker."}, jpeg


# --- following -------------------------------------------------------------------------


def _print(img, k: float):
    """Neutral, bright, thin: silkscreen, and the glare on a track."""
    cv2, np = _cv()
    low, high = img.min(axis=2), img.max(axis=2)
    oval = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (max(3, int(.34 * k) | 1),) * 2)
    thin = (cv2.morphologyEx(low, cv2.MORPH_TOPHAT, oval) > 28) & (low > .55 * high)
    return cv2.dilate(thin.astype(np.uint8), np.ones((3, 3), np.uint8)) > 0


def _along(points, step: float):
    """Points every `step` along a polyline, with the direction there."""
    _, np = _cv()
    out, ways = [], []
    for a, b in zip(points[:-1], points[1:]):
        d = b - a
        n = max(1, int(np.hypot(*d) / step))
        out += [a + d * i / n for i in range(n)]
        ways += [d / (np.hypot(*d) or 1)] * n
    return np.array(out + [points[-1]]), np.array(ways + ways[-1:])


def _leg(face: _Face, points_mm: list) -> dict:
    """Does copper go on along these points? `score` is its weakest point, `at` where it stops."""
    cv2, np = _cv()
    k, points = face.k, face.px(points_mm)
    img, low = face.crop(points, 1.0)
    q = points - low
    grey = cv2.GaussianBlur(img, (0, 0), max(.5, .03 * k)).max(axis=2).astype(np.float32)
    ink = _print(img, k)

    def strip(half: float):
        m = np.zeros(grey.shape, np.uint8)
        cv2.polylines(m, [np.round(q).astype(np.int32)], False, 1, max(1, round(2 * half * k)))
        return m > 0
    route, around = strip(HALF_MM), strip(.45)
    clear = (~ink).astype(np.float32)
    side = (int(k) | 1,) * 2                                 # over 1 mm the light is the same
    level = grey - cv2.boxFilter(grey * clear, -1, side) / (cv2.boxFilter(clear, -1, side) + 1e-3)
    level[ink] = -999

    seen = level[around & ~ink]
    if seen.size < 20:
        return {"verdict": "hidden", "at": points_mm[0]}
    gap, copper = np.percentile(seen, [10, 85])
    if copper - gap < CONTRAST:
        return {"verdict": "unreadable", "at": points_mm[0], "contrast": round(float(copper - gap), 1)}

    light = np.argwhere(route & ~ink & (level > gap + .8 * (copper - gap)))
    ends = []
    for (x, y), given in ((q[0], points_mm[0]), (q[-1], points_mm[-1])):
        away = np.hypot(light[:, 1] - x, light[:, 0] - y) if len(light) else np.array([np.inf])
        if away.min() > SNAP_MM * k:
            return {"verdict": "interrupted", "score": 0.0, "at": given}
        ends.append(tuple(light[away <= away.min() + .06 * k].T))    # all round a via's hole, one track elsewhere

    def reached(score: float):
        """The copper at least this light that touches the start, and whether it touches the end."""
        ok = route & ((level > gap + score * (copper - gap)) | ink)
        labels = cv2.connectedComponents(ok.astype(np.uint8), connectivity=4)[1]
        first = np.setdiff1d(labels[ends[0]], [0])
        return np.isin(labels, first), bool(np.isin(labels[ends[1]], first).any())

    score = next((s for s in np.arange(.8, -.01, -.05) if reached(s)[1]), 0.0) / .8
    path, ways = _along(q, max(1.0, .05 * k))
    if score < HOLDS - 1e-6:
        mine = reached(HOLDS * .8)[0]
        on = [i for i, (x, y) in enumerate(path) if mine[max(0, int(y) - 3):int(y) + 4, max(0, int(x) - 3):int(x) + 4].any()]
        stop = path[on[-1] if on else 0]
        return {"verdict": "interrupted", "score": round(float(score), 2),
                "at": [round(float(v), 1) for v in (stop + low - face.origin) / k]}

    # Print over the gaps beside a track hides whether the route changed track there.
    normal = np.c_[-ways[:, 1], ways[:, 0]]
    covered = np.zeros(len(path))
    offsets = [s * d * k for s in (-1, 1) for d in np.linspace(*BESIDE_MM, 4)]
    for d in offsets:
        x, y = np.clip((path + normal * d).round().astype(int), 0, [grey.shape[1] - 1, grey.shape[0] - 1]).T
        covered += ink[y, x] / len(offsets)
    step = np.hypot(*(q[1:] - q[:-1]).T).sum() / max(1, len(path) - 1) / k
    window = max(1, round(.5 / step))
    bad = np.convolve(covered, np.ones(window) / window, "same") > .3
    run = longest = end = 0
    for i, b in enumerate(bad):
        run = run + 1 if b else 0
        if run > longest:
            longest, end = run, i
    if longest * step > HIDDEN_MM:
        return {"verdict": "hidden", "hidden_mm": round(float(longest * step), 1),
                "at": [round(float(v), 1) for v in (path[max(0, end - longest // 2)] + low - face.origin) / k]}
    return {"verdict": "followed", "score": round(float(score), 2), "hidden": float(bad.mean())}


def _via(face: _Face, point_mm: list):
    """Where, in mm, a dark hole in a ring of copper lies at this point; None when there is none."""
    cv2, np = _cv()
    k, p = face.k, face.px([point_mm])
    img, low = face.crop(p, VIA_MM + .5)
    grey = cv2.GaussianBlur(img, (0, 0), max(.5, .03 * k)).max(axis=2).astype(np.float32)
    r = int(.4 * k) + 1
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
    d = np.hypot(xx, yy) / k
    best = None
    for hole in (.10, .14, .18):
        dot, ring = ((m / max(1, m.sum())).astype(np.float32) for m in (d <= hole, (d > hole + .05) & (d <= hole + .15)))
        inner, outer = cv2.filter2D(grey, -1, dot), cv2.filter2D(grey, -1, ring)
        spread = np.sqrt(np.maximum(cv2.filter2D(grey * grey, -1, ring) - outer * outer, 1))
        s = outer - inner - .8 * spread
        best = s if best is None else np.maximum(best, s)
    yy, xx = np.mgrid[:grey.shape[0], :grey.shape[1]]
    best[np.hypot(xx - (p[0] - low)[0], yy - (p[0] - low)[1]) > VIA_MM * k] = -1
    y, x = np.unravel_index(best.argmax(), best.shape)
    if best[y, x] < 9:
        return None
    return [round(float(v), 2) for v in (np.array([x, y]) + low - face.origin) / k]


def _follow(route: dict, faces: dict, to_front) -> dict:
    """The verdict on a route; `at_mm` and `face` say where it fails."""
    _, np = _cv()
    out = {"a": route["a"], "b": route["b"]}
    results = []
    for i, leg in enumerate(route["legs"]):
        face, points = faces[leg["face"]], leg["points"]
        if i:
            before = route["legs"][i - 1]
            here, there = _via(faces[before["face"]], before["points"][-1]), _via(face, points[0])
            missing = next((n for n, v in ((before["face"], here), (leg["face"], there)) if v is None), None)
            if missing:
                at = before["points"][-1] if missing == before["face"] else points[0]
                return {**out, "verdict": "no_via", "leg": i, "face": missing, "at_mm": at,
                        "message": f"no via is seen here on the {missing}"}
            both = [v if n == "front" else (np.float64(to_front) @ [*v, 1])
                    for n, v in ((before["face"], here), (leg["face"], there))]
            apart = float(np.hypot(*(np.array(both[0]) - both[1])))
            if apart > FACES_MM:
                return {**out, "verdict": "no_via", "leg": i, "face": leg["face"], "at_mm": points[0],
                        "message": f"the via on the {leg['face']} is {apart:.1f} mm from the one on the "
                                   f"{before['face']}: another via"}
        r = _leg(face, points)
        if r["verdict"] != "followed":
            why = {"interrupted": "the copper stops here, or the route crosses a gap",
                   "hidden": "print or glare covers the gaps here: the route may have changed track",
                   "unreadable": "copper and gaps look the same here"}[r["verdict"]]
            return {**out, "verdict": r["verdict"], "leg": i, "face": leg["face"], "at_mm": r["at"], "message": why}
        results.append(r)
    weakest, hidden = min(r["score"] for r in results), max(r["hidden"] for r in results)
    vias = len(results) - 1
    return {**out, "verdict": "followed",
            "confidence": round(max(.3, min(.85, .85 * weakest) - .05 * vias - .3 * hidden), 2)}


def _checked(routes, faces: dict) -> None:
    """Refuse routes that make no sense, before looking at any."""
    def bad(i: int, message: str, remedy: str | None = None):
        raise ToolInputError(f"Route {i + 1}: {message}", remedy=remedy)
    if not isinstance(routes, list) or not routes:
        raise ToolInputError("No routes given.", remedy='Give routes: [{"a": "U1.7", "b": "J1.3", "legs": [{"face": '
                                                        '"front", "points": [[x, y], ...]}]}], in mm.')
    for i, r in enumerate(routes):
        if not isinstance(r, dict) or not all(board_model._is_endpoint(r.get(e)) for e in ("a", "b")):
            bad(i, "'a' and 'b' must be REF.PIN, e.g. U1.7.")
        legs = r.get("legs")
        if not isinstance(legs, list) or not legs or not all(isinstance(g, dict) for g in legs):
            bad(i, "'legs' must list the pieces of the route.", 'A leg is {"face": "front", "points": [[x, y], ...]}.')
        for j, g in enumerate(legs):
            face, points = g.get("face"), g.get("points")
            if face not in ("front", "back"):
                bad(i, "a leg's 'face' must be front or back.")
            if face not in faces:
                bad(i, f"the {face} was not prepared.", "Prepare both faces together with prepare_board_photos.")
            if not isinstance(points, list) or len(points) < 2 or not all(board_model._numbers(p, 2) for p in points):
                bad(i, "a leg's 'points' must be two or more [x, y] in mm.")
            for x, y in points:
                if not _inside(faces[face], x, y):
                    bad(i, f"[{x}, {y}] is outside the board, {faces[face].size[0]} x {faces[face].size[1]} mm.")
            if j and face == legs[j - 1]["face"]:
                bad(i, "after a via the next leg must be on the other face.", "Join legs of the same face into one.")


def _evidence(route: dict, faces: dict) -> dict:
    """The longest leg, as a box on its picture."""
    _, np = _cv()

    def length(leg) -> float:
        p = np.array(leg["points"], float)
        return float(np.hypot(*(p[1:] - p[:-1]).T).sum())
    leg = max(route["legs"], key=length)
    p, edge = faces[leg["face"]].px(leg["points"]), .5 * faces[leg["face"]].k
    return {"photo": f"{leg['face']}.png",
            "box": [round(float(v)) for v in (*np.maximum(p.min(0) - edge, 0), *(p.max(0) + edge))]}


def propose(source: str, path: str, routes: list[dict]) -> dict:
    """Follow each route and save those that hold as hypotheses in the model at `path`."""
    folder, report = _report(source)
    faces = {n: _Face(folder, report, n) for n in report["faces"]}
    _checked(routes, faces)
    if "back" in faces and report["to_front"] is None and any(len(r["legs"]) > 1 for r in routes):
        raise ToolInputError("These photos do not say how the back lies on the front, so a via cannot be followed.",
                             remedy="Run prepare_board_photos again on both photos.")
    layers = board_model._open(path)[1].get("board", {}).get("layers")
    if layers and layers > 2:
        raise ToolInputError(f"The model says this board has {layers} layers: photos cannot show the inner ones.",
                             remedy="Measure with a multimeter and use import_continuity_table.")
    results = [_follow(r, faces, report["to_front"]) for r in routes]
    found = [{"a": r["a"], "b": r["b"], "source": "photo", "confidence": v["confidence"],
              "evidence": _evidence(r, faces)} for r, v in zip(routes, results) if v["verdict"] == "followed"]
    out = {"saved": False, "path": str(path), "routes": results,
           "counts": {v: sum(r["verdict"] == v for r in results) for v in sorted({r["verdict"] for r in results})}}
    if found:
        done = board_model.update(path, {"connections": found})
        out.update({k: done[k] for k in ("saved", "path", "errors", "warnings", "kept_measured") if k in done})
    out["limits"] = LIMITS
    return out
