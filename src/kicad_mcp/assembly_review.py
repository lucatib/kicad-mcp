"""Judge how well a board was assembled, from photos and its KiCad design.

check_board_assembly finds from colour where a part's body is: missing, moved, turned. Polarity marks, solder
and bridges are read better by eye than by a program on a phone photo, so the caller reads them on the
sheets or on view_board_photo and passes what it saw; this module checks every reading against the design
and the photo. A cathode band is checked to lie at the end of the pad the design calls the cathode, a bridge
to cover the gap between two pads with something that is not solder mask, a pad without solder to look
unlike the part's other pads. What holds is a defect or a pass; what the photo cannot settle stays unknown.
Bridges between the pins of a part with several pins are also looked for by the program: a gap that shows
solder where the part's other gaps show mask.
"""
from __future__ import annotations

import math
from pathlib import Path

from . import assembly_check as ac
from . import assembly_quality as aq
from .board_photos import _cv
from .errors import ToolInputError

KINDS = ("polarity", "bridge", "solder", "tombstone")
MEANS = {"pin1": ("1", "A1", "A"), "cathode": ("K", "1"), "positive": ("+", "1"), "negative": ("-", "2")}
STANDS_OUT = 10         # grey levels a polarity mark must differ by from what is around it
MIDDLE = 0.15           # a mark this close to the middle of a part (share of its half length) says no end
NEAR_MM = 0.7           # pads of a part this close are checked for a bridge between them
BRIDGE_SOLDER = 0.2     # share of a gap's free area that is solder, for a joined gap to be a bridge
BRIDGE_ABOVE = 0.15     # and that much more than in the part's typical gap
SOLDER_RING_MM = (0.15, 0.45)
POLAR_REFS = ("D", "LED", "CP", "BT")
POLAR_FOOTPRINTS = ("CP_", "Elec", "Tantal", "Polarized", "LED", "D_")
LIMITS = ["Joints are judged from above: solder under a part, voids and cold joints are not seen.",
          "A bridge is checked where the gap between two pads is not under the part's body.",
          "Polarity is checked from the mark read on the photo; with no reading it stays unknown."]


# --- the readings ----------------------------------------------------------------------


def _pad_name(value) -> tuple[str, str] | None:
    if not isinstance(value, str) or "." not in value:
        return None
    ref, _, number = value.partition(".")
    return (ref, number) if ref and number else None


def _checked(readings, parts: dict) -> list[dict]:
    if readings is None:
        return []
    if not isinstance(readings, list):
        raise ToolInputError("readings must be a list.", remedy='e.g. [{"kind": "polarity", "ref": "D1", '
                                                                 '"mark_mm": [12.3, 4.5], "means": "cathode"}]')
    out = []
    for i, r in enumerate(readings, 1):
        def bad(message: str, remedy: str | None = None):
            raise ToolInputError(f"Reading {i}: {message}", remedy=remedy)
        if not isinstance(r, dict) or r.get("kind") not in KINDS:
            bad(f"'kind' must be one of {', '.join(KINDS)}.")
        kind = r["kind"]
        if kind in ("polarity", "tombstone") or (kind == "bridge" and "between_mm" in r):
            if r.get("ref") not in parts:
                bad(f"there is no part {r.get('ref')!r} in the design.", "Give its reference, e.g. D1.")
        if kind == "polarity":
            if r.get("mark_mm") is not None and not aq.finite(r["mark_mm"], 2):
                bad("'mark_mm' must be [x, y] in mm of the face's picture, or null when no mark is seen.")
            if r.get("means") is not None and r["means"] not in MEANS:
                bad(f"'means' must be one of {', '.join(MEANS)}: the pin the mark points at.")
        if kind in ("bridge", "solder") and "pads" in r:
            pads = r["pads"]
            if not isinstance(pads, list) or not pads or not all(_pad_name(p) for p in pads):
                bad("'pads' must list pads as REF.NUMBER, e.g. U1.3.")
            for p in pads:
                ref, number = _pad_name(p)
                if ref not in parts or not any(q["number"] == number for q in parts[ref]["pads"]):
                    bad(f"there is no pad {p} in the design.")
            if kind == "bridge" and len(pads) != 2:
                bad("a bridge joins two pads: give 'pads': [A, B].")
        if kind == "bridge" and "pads" not in r:
            between = r.get("between_mm")
            if not (isinstance(between, list) and len(between) == 2 and all(aq.finite(p, 2) for p in between)):
                bad("a bridge needs 'pads': [REF.N, REF.M], or 'ref' and 'between_mm': [[x, y], [x, y]].")
        if kind == "solder":
            if "pads" not in r:
                bad("'pads' must list the pads read, e.g. [\"U1.5\"].")
            if r.get("seen") not in ("none", "too_much", "good"):
                bad("'seen' must be none, too_much or good.")
        out.append(r)
    return out


# --- one part on its photo ---------------------------------------------------------------


class _Part:
    """A part of the design as it lies on a prepared photo: its frame, pads and body in picture mm."""

    def __init__(self, pic, part: dict, matrix):
        _, np = _cv()
        self.pic, self.part = pic, part
        self.m = np.asarray(matrix, float)
        self.inv = np.linalg.inv(np.vstack([self.m, [0, 0, 1]]))[:2]
        box, (ux, uy, vx, vy) = ac._local_box(part)
        self.box, self.U, self.V = box, np.array([ux, uy]), np.array([vx, vy])
        self.at = np.array(part["at"], float)
        self.centre_local = np.array([(box[0] + box[2]) / 2, (box[1] + box[3]) / 2])
        corners = [[box[0], box[1]], [box[2], box[1]], [box[2], box[3]], [box[0], box[3]]]
        self.body_mm = self.picture(corners)
        self.pads = {p["number"]: p for p in part["pads"]}

    def picture(self, local):
        """Picture mm of points in the part's own frame."""
        _, np = _cv()
        local = np.asarray(local, float).reshape(-1, 2)
        design = self.at + local[:, :1] * self.U + local[:, 1:] * self.V
        return ac._apply(self.m, design)

    def local(self, picture_mm):
        _, np = _cv()
        d = ac._apply(self.inv, np.asarray(picture_mm, float).reshape(-1, 2)) - self.at
        return np.c_[d @ self.U, d @ self.V]

    def pad_mm(self, number: str):
        return ac._apply(self.m, self.pads[number]["poly"])

    def pad_centre(self, number: str):
        return self.pad_mm(number).mean(0)

    def centre(self):
        return self.picture([self.centre_local])[0]

    def box_mm(self, grow: float = 0.3):
        _, np = _cv()
        pts = np.vstack([self.body_mm] + [self.pad_mm(n) for n in self.pads])
        return [*(pts.min(0) - grow), *(pts.max(0) + grow)]


def _crop(pic, box_mm):
    """Pixels of the picture's maps inside a box in mm: (slice, offset in px)."""
    _, np = _cv()
    a, b = pic.px([box_mm[:2], box_mm[2:]])
    h, w = pic.mask.shape
    x0, y0 = max(0, int(min(a[0], b[0]))), max(0, int(min(a[1], b[1])))
    x1, y1 = min(w, int(math.ceil(max(a[0], b[0]))) + 1), min(h, int(math.ceil(max(a[1], b[1]))) + 1)
    return (slice(y0, y1), slice(x0, x1)), np.array([x0, y0])


def _fill(shape, polys_mm, pic, offset, grow_mm: float = 0.0):
    return ac._fill(shape, [pic.px(p) - offset for p in polys_mm], grow_mm * ac.PX)


def _appearance(pic, part: _Part, number: str, others_mm) -> dict:
    """What a pad and the ring around it show: share of solder, of bare copper, and of solder in the ring."""
    _, np = _cv()
    poly = part.pad_mm(number)
    box = [*(poly.min(0) - .6), *(poly.max(0) + .6)]
    sl, off = _crop(pic, box)
    img = pic.img[sl]
    shape = img.shape[:2]
    hidden = _fill(shape, [part.body_mm], pic, off) | pic.ink[sl] | _fill(shape, others_mm, pic, off, .05)
    pad = _fill(shape, [poly], pic, off, .1) & ~hidden
    ring = (_fill(shape, [poly], pic, off, SOLDER_RING_MM[1]) & ~_fill(shape, [poly], pic, off, SOLDER_RING_MM[0])
            & ~hidden)
    solder, bare = aq.metal(img), aq.copper(img)
    out = {"seen_px": int(pad.sum())}
    if pad.sum() >= 6:
        out.update(solder=float(solder[pad].mean()), copper=float(bare[pad].mean()))
    if ring.sum() >= 10:
        out["spread"] = float(solder[ring].mean())
    return out


def _gap(pic, part: _Part, a: str, b: str) -> dict:
    """What lies between two pads, outside the body: whether something other than solder mask joins them, and
    the share of solder in the gap."""
    cv2, np = _cv()
    pa, pb = part.pad_mm(a), part.pad_mm(b)
    both = np.vstack([pa, pb])
    box = [*(both.min(0) - .2), *(both.max(0) + .2)]
    sl, off = _crop(pic, box)
    shape = pic.mask[sl].shape
    hull = cv2.convexHull(np.float32(both)).reshape(-1, 2)
    fa, fb = _fill(shape, [pa], pic, off), _fill(shape, [pb], pic, off)
    others = [part.pad_mm(n) for n in part.pads if n not in (a, b)]
    hidden = _fill(shape, [part.body_mm], pic, off) | pic.ink[sl] | _fill(shape, others, pic, off, .05)
    between = _fill(shape, [hull], pic, off) & ~fa & ~fb & ~hidden
    out = {"seen_px": int(between.sum()), "at_mm": [float(v) for v in (pa.mean(0) + pb.mean(0)) / 2],
           "box_mm": [float(v) for v in (*both.min(0), *both.max(0))]}
    if between.sum() < 3:
        return out
    solder = aq.metal(pic.img[sl])
    free = (between & ~pic.mask[sl]) | (fa & ~hidden) | (fb & ~hidden)
    labels = cv2.connectedComponents(free.astype(np.uint8), connectivity=8)[1]
    mine = np.setdiff1d(labels[fa & free], [0])
    out.update(solder=float(solder[between].mean()), mask=float(pic.mask[sl][between].mean()),
               joined=bool(mine.size and np.isin(labels[fb & free], mine).any()))
    return out


def _neighbours(part: _Part) -> list[tuple[str, str]]:
    """Pairs of neighbouring pads of one part close enough to be bridged, on different nets."""
    cv2, np = _cv()
    numbers = list(part.pads)
    polys = {n: np.asarray(part.pads[n]["poly"], float) for n in numbers}
    pairs = []
    for i, a in enumerate(numbers):
        for b in numbers[i + 1:]:
            na, nb = part.pads[a].get("net"), part.pads[b].get("net")
            if na and na == nb:
                continue
            d = np.hypot(*(polys[a][:, None, :] - polys[b][None, :, :]).transpose(2, 0, 1)).min()
            if not 0 < d <= NEAR_MM:
                continue
            # next to each other: no other pad lies between them
            hull = cv2.convexHull(np.float32(np.vstack([polys[a], polys[b]])))
            if any(cv2.pointPolygonTest(hull, tuple(float(v) for v in polys[n].mean(0)), False) >= 0
                   for n in numbers if n not in (a, b)):
                continue
            pairs.append((a, b))
    return pairs


# --- the checks ----------------------------------------------------------------------------


def _placement(row: dict, part: _Part, face: str) -> dict:
    verdict, ref = row["verdict"], part.part["ref"]
    at, box = part.centre(), part.box_mm(0.2)
    kw = {"box_mm": box, "ref": ref}
    if verdict == "ok":
        return aq.finding("placement", "pass", .7, face, at, "the body covers its place", **kw)
    if verdict in ("missing", "fitted_but_dnp"):
        why = {"missing": "the solder mask shows between its pads",
               "fitted_but_dnp": "the design says not to fit it, and something covers its place"}[verdict]
        return aq.finding(verdict, "defect", .8, face, at, why, **kw)
    if verdict == "moved":
        return aq.finding("moved", "defect", .7, face, at, f"its body lies {row['shift_mm']} mm off its place",
                          shift_mm=row["shift_mm"], **kw)
    if verdict == "turned":
        return aq.finding("turned", "defect", .6, face, at, f"its edges are turned by {row['turn_deg']} degrees",
                          turn_deg=row["turn_deg"], **kw)
    return aq.finding("placement", "unknown", .5, face, at, row.get("why", "cannot tell"), **kw)


def _needs_polarity(p: dict) -> bool:
    letters = "".join(c for c in p["ref"] if c.isalpha()).upper()
    if len(p["pads"]) > 3:
        return letters not in ("J", "P", "CN", "RN", "R", "C", "L", "TP", "SW")
    return letters in POLAR_REFS or any(k.lower() in p.get("footprint", "").lower() for k in POLAR_FOOTPRINTS)


def _default_means(p: dict) -> str | None:
    letters = "".join(c for c in p["ref"] if c.isalpha()).upper()
    if letters in ("D", "LED"):
        return "cathode"
    if len(p["pads"]) > 3:
        return "pin1"
    return None


def _polarity(reading: dict, part: _Part, face: str) -> dict:
    """Does the mark read lie at the end, or corner, of the pin the design says it should?"""
    cv2, np = _cv()
    p, ref = part.part, part.part["ref"]
    kw = {"box_mm": part.box_mm(0.2), "ref": ref, "source": "reading"}
    mark = reading.get("mark_mm")
    if mark is None:
        return aq.finding("polarity", "unknown", .5, face, part.centre(), "no polarity mark is seen on it", **kw)
    means = reading.get("means") or _default_means(p)
    if means is None:
        raise ToolInputError(f"The reading of {ref} does not say what its mark means.",
                             remedy="Add 'means': cathode, positive, negative or pin1.")
    number = next((n for n in MEANS[means] if n in part.pads), None)
    if number is None:
        raise ToolInputError(f"{ref} has no pad for '{means}' ({' or '.join(MEANS[means])}).",
                             remedy="Say which pin the mark points at with 'means'.")
    pads = np.vstack([part.local([part.pad_centre(n)]) for n in part.pads])
    centre = (pads.max(0) + pads.min(0)) / 2
    half = np.maximum(np.abs(pads - centre).max(0), .1)
    body_half = np.array([(part.box[2] - part.box[0]) / 2, (part.box[3] - part.box[1]) / 2])
    want = (part.local([part.pad_centre(number)])[0] - centre) / half
    seen = (part.local([mark])[0] - centre) / np.maximum(half, body_half)
    at = np.asarray(mark, float)
    if np.any(np.abs(seen) > 1 + .8 / np.maximum(half, body_half)):
        return aq.finding("polarity", "unknown", .3, face, at, f"the mark read is not on {ref}", **kw)
    contrast = _against_body(part, at)
    if contrast < STANDS_OUT:
        return aq.finding("polarity", "unknown", .3, face, at, "nothing stands out where the mark was read",
                          contrast=round(contrast, 1), **kw)
    agree = disagree = 0
    for axis in (0, 1):
        if abs(want[axis]) <= .5:
            continue
        if abs(seen[axis]) <= MIDDLE:
            continue
        if np.sign(seen[axis]) == np.sign(want[axis]):
            agree += 1
        else:
            disagree += 1
    if agree and not disagree:
        return aq.finding("polarity", "pass", .8, face, at, f"the mark is at pad {number} ({means})",
                          contrast=round(contrast, 1), **kw)
    if disagree:
        how = "turned a quarter" if agree else "the wrong way round"
        return aq.finding("polarity", "defect", .8 if not agree else .65, face, at,
                          f"{how}: the mark should be at pad {number} ({means})", contrast=round(contrast, 1), **kw)
    return aq.finding("polarity", "unknown", .4, face, at, "the mark is in the middle of the part: it says no end",
                      **kw)


def _against_body(part: _Part, at) -> float:
    """How much a spot 0.4 mm wide at `at` differs in brightness from most of the part's body, in grey levels."""
    cv2, np = _cv()
    box = part.box_mm(0.6)
    sl, off = _crop(part.pic, box)
    grey = cv2.cvtColor(part.pic.img[sl], cv2.COLOR_BGR2GRAY).astype(np.float32)
    shape = grey.shape
    body = _fill(shape, [part.body_mm], part.pic, off) & ~_fill(shape, [part.pad_mm(n) for n in part.pads],
                                                                    part.pic, off, .1)
    yy, xx = np.mgrid[:shape[0], :shape[1]]
    c = part.pic.px([at])[0] - off
    spot = np.hypot(xx - c[0], yy - c[1]) <= .2 * ac.PX
    if body.sum() < 10 or not spot.any():
        return 0.0
    return float(abs(np.median(grey[spot]) - np.median(grey[body])))


def _bridges(part: _Part, face: str) -> list[dict]:
    """Gaps between neighbouring pads that show solder where the part's other gaps do not."""
    _, np = _cv()
    pairs = _neighbours(part)
    if not pairs:
        return []
    gaps = [(a, b, _gap(part.pic, part, a, b)) for a, b in pairs]
    seen = [(a, b, g) for a, b, g in gaps if "solder" in g]
    ref, out = part.part["ref"], []
    if not seen:
        return [aq.finding("bridge", "unknown", .4, face, part.centre(), "the gaps between its pads are not seen",
                           box_mm=part.box_mm(0.2), ref=ref)]
    joined = [(a, b, g) for a, b, g in seen if g["joined"]]
    typical = float(np.median([g["solder"] for _, _, g in seen]))
    unclear = []
    for a, b, g in joined:
        # the mask between fine pins can be too thin to see: there it takes solder, more than in the other gaps
        if g["solder"] >= BRIDGE_SOLDER and g["solder"] >= typical + BRIDGE_ABOVE and len(seen) >= 3:
            out.append(aq.finding("bridge", "defect", .75, face, g["at_mm"], f"solder joins pads {a} and {b}: the "
                                  "mask does not part them", box_mm=g["box_mm"], ref=ref,
                                  pads=[f"{ref}.{a}", f"{ref}.{b}"], solder=round(g["solder"], 2)))
        else:
            unclear.append(f"{ref}.{a}-{b}")
    if unclear:
        out.append(aq.finding("bridge", "unknown", .4, face, part.centre(), f"the mask is not seen between "
                              f"{len(unclear)} of its {len(seen)} pairs of pins, and no more solder lies there than "
                              "elsewhere: look at them", box_mm=part.box_mm(0.2), ref=ref, gaps=unclear[:12]))
    if not out:
        out.append(aq.finding("bridge", "pass", .7 * len(seen) / len(gaps), face, part.centre(),
                              f"the mask parts its pads in {len(seen)} of {len(gaps)} gaps; the others are not seen",
                              box_mm=part.box_mm(0.2), ref=ref))
    return out


def _bridge_reading(reading: dict, parts: dict, faces: dict) -> dict:
    _, np = _cv()
    if "pads" in reading:
        (ra, a), (rb, b) = (_pad_name(p) for p in reading["pads"])
    else:
        ra = rb = reading["ref"]
        part = parts[ra]
        a = b = None
    part = parts[ra]
    face = part.part["side"]
    if ra != rb:
        return aq.finding("bridge", "unknown", .3, face, part.centre(), "pads of two parts: give the gap with "
                          "'ref' and 'between_mm' instead", ref=ra, source="reading")
    if a is None:
        pts = np.asarray(reading["between_mm"], float)
        a = min(part.pads, key=lambda n: np.hypot(*(part.pad_centre(n) - pts[0])))
        b = min(part.pads, key=lambda n: np.hypot(*(part.pad_centre(n) - pts[1])))
        if a == b:
            return aq.finding("bridge", "refuted", .5, face, pts.mean(0), "both points lie on the same pad",
                              ref=ra, source="reading")
    kw = {"ref": ra, "pads": [f"{ra}.{a}", f"{ra}.{b}"], "source": "reading"}
    na, nb = part.pads[a].get("net"), part.pads[b].get("net")
    g = _gap(part.pic, part, a, b)
    at = (part.pad_centre(a) + part.pad_centre(b)) / 2
    if "solder" not in g:
        return aq.finding("bridge", "unknown", .4, face, at, "the gap is under the body or the print", **kw)
    kw.update(box_mm=g["box_mm"], solder=round(g["solder"], 2), mask=round(g["mask"], 2))
    if na and na == nb:
        return aq.finding("bridge", "pass", .5, face, at, f"pads {a} and {b} are on the same net ({na}): joining "
                          "them does no harm", **kw)
    if not g["joined"]:
        return aq.finding("bridge", "refuted", .7, face, at, "the solder mask parts the two pads", **kw)
    if g["solder"] >= BRIDGE_SOLDER:
        return aq.finding("bridge", "defect", .8, face, at, f"nothing but solder between pads {a} and {b}, on "
                          "different nets", **kw)
    return aq.finding("bridge", "unknown", .4, face, at, "no mask between the pads, and little solder: bare board?",
                      **kw)


def _solder(reading: dict, parts: dict) -> list[dict]:
    _, np = _cv()
    out = []
    for name in reading["pads"]:
        ref, number = _pad_name(name)
        part = parts[ref]
        face = part.part["side"]
        others = [part.pad_mm(n) for n in part.pads if n != number]
        mine = _appearance(part.pic, part, number, others)
        poly = part.pad_mm(number)
        kw = {"ref": ref, "pads": [name], "source": "reading", "box_mm": [*(poly.min(0) - .15), *(poly.max(0) + .15)]}
        at = poly.mean(0)
        if "solder" not in mine:
            out.append(aq.finding("solder", "unknown", .4, face, at, "the pad is hidden under the part or the print",
                                  **kw))
            continue
        area = abs(_area(poly))
        peers = [_appearance(part.pic, part, n, [part.pad_mm(m) for m in part.pads if m != n])
                 for n in part.pads if n != number and .5 <= abs(_area(part.pad_mm(n))) / area <= 2]
        peers = [p for p in peers if "solder" in p]
        typical = float(np.median([p["solder"] for p in peers])) if peers else None
        kw.update(solder=round(mine["solder"], 2), copper=round(mine["copper"], 2))
        seen = reading["seen"]
        if seen == "none":
            low = aq.robust_outlier(-mine["solder"], [-p["solder"] for p in peers])
            if mine["copper"] >= .35 or (low >= 3 and mine["solder"] < .25):
                out.append(aq.finding("solder", "defect", .6 if mine["copper"] >= .35 else .5, face, at,
                                      "bare copper or no solder on the pad", **kw))
            elif typical is not None and typical > .3 and abs(mine["solder"] - typical) < .15:
                out.append(aq.finding("solder", "refuted", .5, face, at, "the pad looks like the part's other pads",
                                      **kw))
            else:
                out.append(aq.finding("solder", "unknown", .4, face, at, "the photo does not settle it", **kw))
        elif seen == "too_much":
            spread = [p["spread"] for p in peers if "spread" in p]
            if "spread" not in mine:
                out.append(aq.finding("solder", "unknown", .4, face, at, "around the pad is not seen", **kw))
                continue
            z = aq.robust_outlier(mine["spread"], spread)
            if mine["spread"] >= .35 and (z >= 3 or not spread):
                out.append(aq.finding("solder", "defect" if spread else "unknown", .5, face, at,
                                      "solder spreads beyond the pad", spread=round(mine["spread"], 2), **kw))
            elif spread and abs(mine["spread"] - float(np.median(spread))) < .1:
                out.append(aq.finding("solder", "refuted", .5, face, at, "no more solder around it than around the "
                                      "part's other pads", **kw))
            else:
                out.append(aq.finding("solder", "unknown", .4, face, at, "the photo does not settle it", **kw))
        else:
            near = typical is None or abs(mine["solder"] - typical) < .2
            if mine["solder"] >= .3 and mine["copper"] < .2 and near:
                out.append(aq.finding("solder", "pass", .5, face, at, "solder covers the pad like the others", **kw))
            else:
                out.append(aq.finding("solder", "unknown", .4, face, at, "the pad does not look like a good joint",
                                      **kw))
    return out


def _area(poly) -> float:
    _, np = _cv()
    x, y = np.asarray(poly, float).T
    return .5 * float(np.dot(x, np.roll(y, 1)) - np.dot(y, np.roll(x, 1)))


def _odd_pads(part: _Part, face: str) -> list[dict]:
    """Pads that look much barer than the part's others: worth a look, not a verdict."""
    numbers = list(part.pads)
    if len(numbers) < 2:
        return []
    seen = {}
    for n in numbers:
        a = _appearance(part.pic, part, n, [part.pad_mm(m) for m in numbers if m != n])
        if "solder" in a:
            seen[n] = a
    out = []
    for n, a in seen.items():
        peers = [b["solder"] for m, b in seen.items() if m != n]
        if len(peers) >= 3:
            odd = aq.robust_outlier(-a["solder"], [-p for p in peers]) >= 4 and a["solder"] < .2
        else:
            odd = bool(peers) and max(peers) - a["solder"] > .5
        if odd or a["copper"] >= .5:
            poly = part.pad_mm(n)
            out.append(aq.finding("solder", "unknown", .4, face, poly.mean(0),
                                  "the pad looks barer than the part's others: look at it",
                                  box_mm=[*(poly.min(0) - .15), *(poly.max(0) + .15)], ref=part.part["ref"],
                                  pads=[f"{part.part['ref']}.{n}"], solder=round(a["solder"], 2)))
    return out


def _tombstone(reading: dict, part: _Part, row: dict) -> dict:
    face, ref = part.part["side"], part.part["ref"]
    kw = {"ref": ref, "source": "reading", "box_mm": part.box_mm(0.2)}
    if len(part.pads) != 2:
        return aq.finding("tombstone", "unknown", .3, face, part.centre(), "only parts with two pads stand on end",
                          **kw)
    a, b = list(part.pads)
    pa = _appearance(part.pic, part, a, [part.pad_mm(b)])
    pb = _appearance(part.pic, part, b, [part.pad_mm(a)])
    if "solder" not in pa or "solder" not in pb:
        return aq.finding("tombstone", "unknown", .4, face, part.centre(), "its pads are not seen", **kw)
    differ = abs(pa["solder"] - pb["solder"]) + abs(pa["copper"] - pb["copper"])
    covered = row.get("covered")
    if covered is not None and covered < ac.FITTED and differ >= .25:
        return aq.finding("tombstone", "defect", .7, face, part.centre(), "the mask shows under its place and its "
                          "two pads look different: it stands on one", differ=round(differ, 2), **kw)
    if row.get("verdict") == "ok" and differ < .15:
        return aq.finding("tombstone", "refuted", .5, face, part.centre(), "its body covers its place and both "
                          "pads look alike", **kw)
    return aq.finding("tombstone", "unknown", .4, face, part.centre(), "the photo does not settle it",
                      differ=round(differ, 2), **kw)


# --- the tool --------------------------------------------------------------------------------


def review(source: str, path: str, readings: list[dict] | None = None, output_dir: str | None = None,
           board: str | None = None, supplier: str | None = None) -> tuple[dict, list[bytes]]:
    """Judge one assembled board against its design; write a report and annotated pictures."""
    folder, report = ac.prepared(source)
    plan = ac.design(path)
    by_ref = {p["ref"]: p for p in plan["parts"]}
    readings = _checked(readings, by_ref)
    label = aq.label_of(board or folder.name)
    out_dir = Path(output_dir).expanduser().resolve() if output_dir else folder / "assembly"
    findings: list[dict] = []
    parts: dict[str, _Part] = {}
    rows: dict[str, dict] = {}
    pictures: dict[str, tuple] = {}
    warnings: list[str] = []
    for face in ("front", "back"):
        mine = [p for p in plan["parts"] if p["side"] == face]
        if not mine:
            continue
        pic = ac._load(folder, report, face)
        if pic is None:
            warnings.append(f"no photo of the {face}: its {len(mine)} parts are unknown")
            for p in mine:
                findings.append(aq.finding("placement", "unknown", 1.0, face, p["at"], f"no photo of the {face}",
                                           ref=p["ref"]))
            continue
        how, matrix, fit, margin = ac._orient(pic, mine, plan["size"], face == "back")
        if margin < .05:
            warnings.append(f"{face}: the way the board lies in the photo is uncertain ({how}?)")
        pictures[face] = (pic, how)
        for p, row in zip(mine, ac.judge_all(pic, plan, face, matrix)):
            part = parts[p["ref"]] = _Part(pic, p, matrix)
            rows[p["ref"]] = row
            findings.append(_placement(row, part, face))
    read_polarity = {r["ref"] for r in readings if r["kind"] == "polarity"}
    read_solder = {_pad_name(n)[0] for r in readings if r["kind"] == "solder" for n in r["pads"]}
    unread_solder = []
    for ref, part in parts.items():
        row, face = rows[ref], part.part["side"]
        fitted = row["verdict"] not in ("missing", "not_visible") and not (part.part.get("dnp")
                                                                            and row["verdict"] == "ok")
        if not fitted:
            continue
        if _needs_polarity(part.part) and ref not in read_polarity:
            findings.append(aq.finding("polarity", "unknown", .5, face, part.centre(), "its polarity mark was not "
                                       "read: look at it and pass a reading", box_mm=part.box_mm(0.2), ref=ref))
        findings += _bridges(part, face)
        if ref not in read_solder:
            odd = _odd_pads(part, face)
            findings += odd
            if not odd:
                unread_solder.append(ref)
    for r in readings:
        if r["kind"] in ("polarity", "tombstone", "bridge"):
            ref = r.get("ref") or _pad_name(r["pads"][0])[0]
            if ref not in parts:
                findings.append(aq.finding(r["kind"], "unknown", 1.0, by_ref[ref]["side"], by_ref[ref]["at"],
                                           f"no photo of the {by_ref[ref]['side']}", ref=ref, source="reading"))
                continue
        if r["kind"] == "polarity":
            findings.append(_polarity(r, parts[r["ref"]], parts[r["ref"]].part["side"]))
        elif r["kind"] == "tombstone":
            f = _tombstone(r, parts[r["ref"]], rows[r["ref"]])
            if f["status"] == "defect":     # it is there, standing: not missing
                findings = [g for g in findings if not (g.get("ref") == r["ref"] and g["kind"] == "missing")]
            findings.append(f)
        elif r["kind"] == "bridge":
            findings.append(_bridge_reading(r, parts, pictures))
        else:
            if any(_pad_name(n)[0] not in parts for n in r["pads"]):
                continue
            findings += _solder(r, parts)
    aq.number(findings)
    summary = aq.score(findings, unchecked=len(unread_solder))
    result = {"kind": "board", "mode": "with_design", "board": label, "supplier": supplier, "design": str(path),
              "photos": str(folder), "summary": summary, "faces": {f: {"lies": how} for f, (_, how) in
                                                                   pictures.items()},
              "findings": findings, "not_read": {"solder": unread_solder}, "warnings": warnings,
              "coordinates": "at_mm and box_mm are mm on that face's prepared picture, as view_board_photo shows "
                             "them.", "limits": LIMITS}
    images = {}
    for face, (pic, _) in pictures.items():
        title = (f"{label} {face}: score {summary['score'] if summary['judged'] else 'none (nothing checked)'}, {summary['defects']} defects, "
                 f"{summary['unknown']} unknown, seen {round(100 * summary['seen'])}%")
        images[face] = aq.annotate(pic.img, pic.px, pic.size, findings, face, title)
    aq.save(out_dir, label, result, images)
    todo = [f["ref"] for f in findings if f["kind"] == "polarity" and f["status"] == "unknown"
            and f["source"] == "auto"]
    if todo:
        result["next"] = ("Read the polarity marks of " + ", ".join(todo[:30]) + (" ..." if len(todo) > 30 else "")
                          + " on check_board_assembly's sheets or view_board_photo, and call again with readings "
                            '[{"kind": "polarity", "ref": ..., "mark_mm": [x, y], "means": "cathode"}].')
    return result, list(images.values())
