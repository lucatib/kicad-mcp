"""What the assembly checks share: findings, scores, annotated pictures, reports and supplier batches.

A finding is one thing looked at on one board: where it is in millimetres of that face's prepared picture,
what kind of fault it is about, and its status. The status is `defect` when the photo shows the fault,
`pass` only when the photo shows the thing is right, `unknown` when the photo cannot settle it, and
`differs` when, without a design, one board differs from the others: what differs is reported, not which
board is right. A reading of the caller that the photo contradicts is `refuted` and counts for nothing.
"""
from __future__ import annotations

import json
import math
from pathlib import Path

from .board_photos import _cv
from .errors import ToolInputError

STATUSES = ("defect", "differs", "unknown", "pass", "refuted")
WEIGHTS = {  # points off 100 for a certain defect of this kind
    "missing": 10, "polarity": 10, "bridge": 10, "fitted_but_dnp": 8, "tombstone": 8, "solder": 5,
    "moved": 4, "turned": 3, "skewed": 3,
    "presence_differs": 8, "orientation_differs": 8, "skew_differs": 3, "asymmetric": 4, "differs": 3,
}
DIFFERS_SHARE = 0.5     # a difference a majority of boards disagrees with counts half a defect
COLOURS = {"defect": (40, 40, 230), "differs": (0, 140, 255), "unknown": (0, 215, 255), "pass": (60, 190, 60),
           "refuted": (170, 170, 170)}
SHOW_PX = 1800
REPORT_SCHEMA = 1


def finding(kind: str, status: str, confidence: float, face: str, at_mm, why: str, *, box_mm=None,
            source: str = "auto", **extra) -> dict:
    assert status in STATUSES, status
    out = {"kind": kind, "status": status, "confidence": round(float(max(0.0, min(1.0, confidence))), 2),
           "face": face, "at_mm": [round(float(v), 2) for v in at_mm], "why": why, "source": source}
    if box_mm is not None:
        out["box_mm"] = [round(float(v), 2) for v in box_mm]
    out.update({k: _plain(v) for k, v in extra.items() if v is not None})
    return out


def _plain(value):
    """numpy's numbers and flags as JSON's own."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if hasattr(value, "item") and not isinstance(value, (str, bytes)):
        value = value.item()
    if isinstance(value, float):
        return round(value, 3)
    return value


def score(findings: list[dict], unchecked: int = 0, compared: bool = False) -> dict:
    """100 less the weighted defects; `seen` is the share of checks the photos settled.

    `compared`: the board was set against something (other boards, peers of its package), so no finding means
    nothing differed; otherwise a board with no finding at all was not judged.
    """
    off = 0.0
    counts = {s: 0 for s in STATUSES}
    for f in findings:
        counts[f["status"]] += 1
        w = WEIGHTS.get(f["kind"], 3) * f["confidence"]
        if f["status"] == "defect":
            off += w
        elif f["status"] == "differs" and f.get("odd_one_out"):
            off += DIFFERS_SHARE * w
    settled = counts["pass"] + counts["defect"]
    total = settled + counts["unknown"] + counts["differs"] + unchecked
    out = {"score": max(0, round(100 - off)), "judged": True, "defects": counts["defect"],
           "differs": counts["differs"], "unknown": counts["unknown"] + unchecked, "passed": counts["pass"],
           "seen": round(settled / total, 2) if total else 0.0}
    if not total and not compared:   # 100 would read as a perfect board
        out.update(score=None, judged=False, why="nothing could be checked on these photos: no score")
    return out


def number(findings: list[dict]) -> list[dict]:
    """Worst first, numbered: the numbers are those drawn on the pictures."""
    order = {s: i for i, s in enumerate(STATUSES)}
    findings.sort(key=lambda f: (order[f["status"]], -f["confidence"], f["face"], f["at_mm"][1], f["at_mm"][0]))
    for i, f in enumerate(findings, 1):
        f["id"] = i
    return findings


def annotate(img, to_px, size_mm, findings: list[dict], face: str, title: str) -> bytes:
    """The face with each finding boxed in the colour of its status and numbered; passes as small dots."""
    cv2, np = _cv()
    corner0, corner1 = to_px([[-1.0, -1.0]])[0], to_px([[size_mm[0] + 1, size_mm[1] + 1]])[0]
    x0, y0 = np.maximum(np.floor(np.minimum(corner0, corner1)), 0).astype(int)
    x1, y1 = np.ceil(np.maximum(corner0, corner1)).astype(int)
    x1, y1 = min(x1, img.shape[1]), min(y1, img.shape[0])
    zoom = min(1.0, SHOW_PX / max(x1 - x0, y1 - y0, 1))
    pic = cv2.resize(np.ascontiguousarray(img[y0:y1, x0:x1]), None, fx=zoom, fy=zoom, interpolation=cv2.INTER_AREA)
    pic = (pic * .75).astype(np.uint8)       # darker, so that the marks stand out

    def at(points):
        return (to_px(points) - [x0, y0]) * zoom
    mine = [f for f in findings if f["face"] == face]
    for f in sorted(mine, key=lambda f: STATUSES.index(f["status"]), reverse=True):
        colour = COLOURS[f["status"]]
        if f["status"] == "pass":
            c = at([f["at_mm"]])[0]
            cv2.circle(pic, (int(c[0]), int(c[1])), 4, colour, -1, cv2.LINE_AA)
            continue
        box = f.get("box_mm") or [f["at_mm"][0] - .6, f["at_mm"][1] - .6, f["at_mm"][0] + .6, f["at_mm"][1] + .6]
        a, b = at([box[:2], box[2:]])
        a, b = np.minimum(a, b) - 3, np.maximum(a, b) + 3
        cv2.rectangle(pic, (int(a[0]), int(a[1])), (int(b[0]), int(b[1])), colour, 2, cv2.LINE_AA)
        label = str(f.get("id", ""))
        where = (int(b[0]) + 2, max(12, int(a[1]) + 10))
        for c, w in (((0, 0, 0), 4), (colour, 1)):
            cv2.putText(pic, label, where, cv2.FONT_HERSHEY_SIMPLEX, .5, c, w + 1 if w == 1 else w, cv2.LINE_AA)
    bar = np.full((48, pic.shape[1], 3), 255, np.uint8)
    cv2.putText(bar, title[:110], (6, 19), cv2.FONT_HERSHEY_SIMPLEX, .52, (0, 0, 0), 1, cv2.LINE_AA)
    x = 6
    for status in ("defect", "differs", "unknown", "pass"):
        cv2.rectangle(bar, (x, 28), (x + 14, 42), COLOURS[status], -1)
        cv2.putText(bar, status, (x + 18, 41), cv2.FONT_HERSHEY_SIMPLEX, .45, (0, 0, 0), 1, cv2.LINE_AA)
        x += 100
    return cv2.imencode(".jpg", np.vstack([bar, pic]), [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()


def label_of(value: str) -> str:
    safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in str(value)).strip("._")
    if not safe:
        raise ToolInputError(f"{value!r} cannot name a board.", remedy="Use letters, digits, - or _.")
    return safe[:60]


def save(folder: Path, label: str, report: dict, pictures: dict[str, bytes]) -> dict:
    """Write the report and its pictures; the report says where they are."""
    folder.mkdir(parents=True, exist_ok=True)
    files = {}
    for face, data in pictures.items():
        file = folder / f"{label}-{face}.jpg"
        file.write_bytes(data)
        files[face] = str(file)
    report["pictures"] = files
    file = folder / f"{label}.json"
    report["report"] = str(file)
    file.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return report


# --- what the pictures show --------------------------------------------------------------


def metal(img):
    """Solder and tin: light and without colour. Bright print is told apart by its thin strokes elsewhere."""
    cv2, np = _cv()
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    sat, val = hsv[..., 1].astype(np.float32), hsv[..., 2].astype(np.float32)
    return (sat < 75) & (val > 110) & (sat < .45 * val)


def copper(img):
    """Bare copper: orange to gold, strongly coloured."""
    cv2, np = _cv()
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    return (hsv[..., 0] >= 5) & (hsv[..., 0] <= 25) & (hsv[..., 1] > 100) & (hsv[..., 2] > 90)


def stands_out(grey, centre_px, k: float) -> float:
    """How much a spot about 0.4 mm wide differs in brightness from its surroundings, in grey levels."""
    _, np = _cv()
    h, w = grey.shape
    yy, xx = np.mgrid[:h, :w]
    d = np.hypot(xx - centre_px[0], yy - centre_px[1]) / k
    spot, ring = grey[d <= .2], grey[(d > .35) & (d <= .6)]
    if spot.size < 3 or ring.size < 6:
        return 0.0
    return float(abs(np.median(spot) - np.median(ring)))


def robust_outlier(value: float, peers: list[float]) -> float:
    """How far a value lies above its peers, in robust standard deviations (0 with fewer than 3 peers)."""
    _, np = _cv()
    if len(peers) < 3:
        return 0.0
    p = np.asarray(peers, float)
    mid = float(np.median(p))
    spread = 1.4826 * float(np.median(np.abs(p - mid))) + .05
    return (value - mid) / spread


# --- supplier batches ----------------------------------------------------------------------


def _read(file: str) -> dict:
    path = Path(file).expanduser().resolve()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        data["findings"], data["summary"]["score"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ToolInputError(f"{path} is not an assembly report.",
                             remedy="Pass the .json files written by review_board_assembly or "
                                    "compare_board_assemblies.") from exc
    return data


def batch(reports: list[str], supplier: str | None = None) -> dict:
    """Scores per supplier from saved reports: each board once, the latest report of it."""
    if not isinstance(reports, list) or not reports or not all(isinstance(r, str) for r in reports):
        raise ToolInputError("No reports given.", remedy="Pass the paths of the .json reports, one per board.")
    boards: dict[tuple, dict] = {}
    for file in reports:
        r = _read(file)
        if r.get("kind") == "batch":
            raise ToolInputError(f"{file} is already a batch.", remedy="Pass the reports of single boards.")
        who = supplier or r.get("supplier") or "unnamed supplier"
        boards[(who, r.get("board"))] = r
    groups: dict[str, list[dict]] = {}
    for (who, _), r in boards.items():
        groups.setdefault(who, []).append(r)
    out = {"kind": "batch", "suppliers": {}}
    for who, rows in sorted(groups.items()):
        judged = [r for r in rows if r["summary"]["score"] is not None]
        scores = [r["summary"]["score"] for r in judged]
        kinds: dict[str, int] = {}
        for r in rows:
            for f in r["findings"]:
                if f["status"] == "defect" or (f["status"] == "differs" and f.get("odd_one_out")):
                    kinds[f["kind"]] = kinds.get(f["kind"], 0) + 1
        clean = [r for r in judged if not r["summary"]["defects"]]
        seen = [r["summary"]["seen"] for r in rows]
        out["suppliers"][who] = {
            "boards": len(rows), "boards_judged": len(judged),
            "score": round(sum(scores) / len(scores), 1) if scores else None, "worst": min(scores, default=None),
            "worst_board": min(judged, key=lambda r: r["summary"]["score"]).get("board") if judged else None,
            "boards_without_defects": round(len(clean) / len(judged), 2) if judged else None,
            "defects_per_board": round(sum(r["summary"]["defects"] for r in rows) / len(rows), 2),
            "faults_by_kind": dict(sorted(kinds.items(), key=lambda kv: -kv[1])),
            "seen": round(sum(seen) / len(seen), 2),
            "boards_scored": {r.get("board"): r["summary"]["score"] for r in rows},
        }
        if len(judged) < len(rows):
            out["suppliers"][who]["not_judged"] = [r.get("board") for r in rows if r not in judged]
        if not judged:
            out["suppliers"][who]["note"] = "The photos settled nothing on these boards: no score."
        elif min(seen) < .5:
            out["suppliers"][who]["note"] = ("The photos settled less than half of the checks on some boards: the "
                                             "score says little about what they could not show.")
    if len(out["suppliers"]) > 1:
        out["ranking"] = sorted((w for w in out["suppliers"] if out["suppliers"][w]["score"] is not None),
                                key=lambda w: -out["suppliers"][w]["score"])
    out["how"] = ("score: 100 less, for each defect, its weight times its confidence (missing, polarity and bridge "
                  "10; tombstone and fitted_but_dnp 8; solder 5; moved 4; turned and skewed 3); a difference most "
                  "boards disagree with counts half. seen: share of checks the photos settled. Unknowns cost "
                  "nothing and earn nothing.")
    return out


def finite(values, count: int) -> bool:
    return (isinstance(values, (list, tuple)) and len(values) == count
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in values))
