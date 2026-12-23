"""Find the tracks of a prepared board photo by themselves, and which vias and pins each one joins.

A track is a lane between two gaps, and that is what is looked for: thin lines (the gaps) in the
colour channel that shows them best, then places with such a line on both sides. A ground pour has
none, so it is never taken for a track. From every via and named pin a front spreads along the lanes;
where two fronts meet cheaply the two are joined. Crossing a gap, or a long stretch without a lane,
costs more than a front may spend, so a doubtful join is left out, not guessed.

Made for a face without parts. On a real board (the back of a CAN decoder, photographed by lamp light)
22 of 28 joins read by eye were found and 2 wrong ones added; on its front, crowded with parts, their
edges pass for gaps and little of what was found was a track.

Whatever is found is a hypothesis: photos cannot confirm a connection.
"""
from __future__ import annotations

import heapq

from . import board_model
from .board_photos import _cv
from .board_tracks import VIEW_PX, _Face, _inside, _print, _report
from .errors import ToolInputError

DARK = 0.8               # a via's hole against what is around it
CELL_MM = 0.05           # the grid the fronts spread on
BESIDE_MM = (0.2, 0.26, 0.32, 0.38, 0.45)   # from the middle of a track to its gaps
SPEND = 0.4              # what each of two fronts may spend: about this many mm without a lane
WALL = 0.4               # a gap at least this clear is never crossed
JUMP = 0.28              # what a join may spend within half a millimetre: more is a jump to the next track
LANE = 0.2               # a lane at least this clear counts as seen
SEEN = 0.75              # share of a join that must run on lanes seen
UNDER_MM = 12            # how far a track may be supposed to go straight on under a part
NEARBY_MM = 0.8          # how far before it the track is last seen
STRAIGHT = 0.95          # and how nearly opposite its two ends must run
ASIDE_MM = 0.25          # and how far out of line they may be
PAD_ROUND_MM = 0.15      # solder round a pad
HOLE_MM = 0.22           # a via's hole and ring, or a pin's pad, free to cross
BOTH_MM = 0.2            # the same via on the two faces, lined up to about 0.1 mm
HOLE_LEVEL = 9           # grey levels between a via's ring and its hole
LIMITS = ["Every connection is a hypothesis: measure it (check_board_model lists the least certain first).",
          "A via missing from vias_on_both_mm may only be hidden on the other face; one listed proves the via, not the net.",
          "A net with a low confidence may join two tracks that run side by side: look at the picture.",
          "Tracks under parts, text or glare are not seen, and a pour (often ground) is not followed."]


def _lines(channel, k: float, seen=None):
    """How much each pixel lies on a thin line lighter than both its sides, print and parts (not `seen`) left out."""
    cv2, np = _cv()
    r = int(.7 * k)
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1] / k
    best = None
    for a in np.arange(0, np.pi, np.pi / 16):
        u, w = xx * np.cos(a) + yy * np.sin(a), yy * np.cos(a) - xx * np.sin(a)
        along = np.exp(-(u / .28) ** 2 / 2)
        middle, sides = along * np.exp(-(w / .07) ** 2 / 2), along * np.exp(-((np.abs(w) - .22) / .06) ** 2 / 2)
        middle, sides = (m.astype(np.float32) / m.sum() for m in (middle, sides))
        if seen is None:
            out = cv2.filter2D(channel, -1, middle - sides)
        else:
            on, off = cv2.filter2D(seen, -1, middle), cv2.filter2D(seen, -1, sides)
            out = cv2.filter2D(channel * seen, -1, middle) / np.maximum(on, .05) - \
                cv2.filter2D(channel * seen, -1, sides) / np.maximum(off, .05)
            out = np.where((on > .25) & (off > .4), out, 0)
        best = out if best is None else np.maximum(best, out)
    return best


def _mask_hue(img, board=None):
    """Which pixels have the solder mask's colour; all of them when the mask is grey, black or white."""
    cv2, np = _cv()
    board = np.ones(img.shape[:2], bool) if board is None else board
    lab = cv2.cvtColor(img, cv2.COLOR_BGR2LAB).astype(np.float32)
    chroma = np.hypot(lab[..., 1] - 128, lab[..., 2] - 128)
    hue = np.arctan2(lab[..., 2] - 128, lab[..., 1] - 128)
    clear = board & (chroma > 8)
    if clear.sum() < .15 * board.sum():               # parts are grey: a crowded face shows little of its mask
        return np.ones(img.shape[:2], bool)
    bins = np.bincount(((hue[clear] + np.pi) / (2 * np.pi) * 36).astype(int) % 36, minlength=36)
    main = (bins.argmax() + .5) / 36 * 2 * np.pi - np.pi
    return (chroma > 4) & (np.abs((hue - main + np.pi) % (2 * np.pi) - np.pi) < 1.0)


def _bare(face: _Face, ink):
    """Where solder mask is seen: not print, solder, a part or the table."""
    cv2, np = _cv()
    img, k = cv2.GaussianBlur(face.img, (0, 0), max(.5, .05 * face.k)), face.k
    h, w = img.shape[:2]
    x0, y0 = np.maximum(face.px([[.3, .3]])[0].astype(int), 0)
    x1, y1 = np.minimum((face.px([face.size])[0] - .3 * k).astype(int), [w, h])
    board = np.zeros((h, w), bool)
    board[y0:y1, x0:x1] = True
    board &= _mask_hue(img, board)
    solid = cv2.morphologyEx(board.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((int(.35 * k) | 1,) * 2, np.uint8))
    return (solid > 0) & ~ink


def _gaps(img, k: float, bare, seen=None):
    """The gaps, 1 where they are clear, in each colour channel that could show them."""
    cv2, np = _cv()
    lab = cv2.GaussianBlur(cv2.cvtColor(img, cv2.COLOR_BGR2LAB), (0, 0), max(.5, .03 * k)).astype(np.float32)
    dark = _lines(-lab[..., 0], k, seen)
    found = [("darker", dark)]
    for axis, names in ((1, ("redder", "greener")), (2, ("yellower", "bluer"))):
        both = [_lines(sign * lab[..., axis], k, seen) for sign in (1, -1)]
        # a gap is darker than copper, whatever its hue: the other sign would follow the gaps as tracks
        like = [float((np.maximum(b[bare], 0) * np.maximum(dark[bare], 0)).mean()) if bare.any() else 0 for b in both]
        i = int(like[1] > like[0])
        found.append((names[i], both[i]))
    for name, out in found:
        yield name, out / max(float(np.percentile(out[bare], 98)) if bare.any() else 0, .3)


def _lanes(gaps, k: float):
    """Near 1 in the middle of a track with a gap on both sides, below 0 on a gap."""
    cv2, np = _cv()
    size = gaps.shape[::-1]
    best = np.full(gaps.shape, -9, np.float32)
    n = int(.5 * k) | 1
    for a in np.arange(0, np.pi, np.pi / 12):
        c, d = n // 2, np.array([np.cos(a), np.sin(a)])
        line = np.zeros((n, n), np.float32)
        cv2.line(line, *(tuple(int(v) for v in np.round(c + s * c * d)) for s in (-1, 1)), 1.0, 1)
        mean = cv2.filter2D(gaps, -1, line / line.sum())

        def beside(sign: int):
            moved = [cv2.warpAffine(mean, np.float32([[1, 0, sign * b * k * d[1]], [0, 1, -sign * b * k * d[0]]]), size)
                     for b in BESIDE_MM]
            return np.maximum.reduce(moved)
        best = np.maximum(best, np.minimum(np.minimum(beside(-1), beside(1)), 1))
    return best - 1.2 * np.maximum(gaps, 0)


def _holes(face: _Face, ink) -> list[list[float]]:
    """Vias: dark holes in a ring of copper, away from print. In mm on this face."""
    cv2, np = _cv()
    k = face.k
    grey = cv2.GaussianBlur(face.img, (0, 0), max(.5, .03 * k)).max(axis=2).astype(np.float32)
    r = int(.4 * k) + 1
    yy, xx = np.mgrid[-r:r + 1, -r:r + 1]
    d = np.hypot(xx, yy) / k
    best = np.full(grey.shape, -1, np.float32)
    for hole in (.10, .14, .18):
        dot, ring = ((m / max(1, m.sum())).astype(np.float32) for m in (d <= hole, (d > hole + .05) & (d <= hole + .15)))
        inner, outer = cv2.filter2D(grey, -1, dot), cv2.filter2D(grey, -1, ring)
        spread = np.sqrt(np.maximum(cv2.filter2D(grey * grey, -1, ring) - outer * outer, 1))
        best = np.maximum(best, outer - inner - .8 * spread)
    # the bend of a gap looks like a hole, but no darker than the gap
    least = cv2.erode(grey, np.ones((int(.12 * k) | 1,) * 2, np.uint8))
    around = cv2.blur(grey, (int(.6 * k) | 1,) * 2)
    printed = cv2.boxFilter(ink.astype(np.float32), -1, (int(1.1 * k) | 1,) * 2)
    peak = cv2.dilate(best, np.ones((int(.6 * k) | 1,) * 2, np.uint8))
    y, x = np.where((best == peak) & (best >= HOLE_LEVEL) & (printed < .3) & (least < DARK * around))
    mm = (np.c_[x, y] - face.origin) / k
    ok = (mm > .5).all(1) & (mm < np.array(face.size) - .5).all(1)
    return mm[ok].round(2).tolist()


def _spread(lanes, gaps, bare, seeds, k: float, origin, sizes=None, ends=None):
    """Fronts from every seed along the lanes; the joins they make, cheapest first, with their paths in mm."""
    cv2, np = _cv()
    shape = (int(lanes.shape[1] / k / CELL_MM), int(lanes.shape[0] / k / CELL_MM))
    lane = cv2.resize(lanes, shape, interpolation=cv2.INTER_AREA)
    kx, ky = shape[0] / lanes.shape[1], shape[1] / lanes.shape[0]
    cost = np.where(lane > 0, np.clip(1 - lane / .4, .01, 1), 1 - 4 * lane)
    gap = cv2.resize(gaps, shape, interpolation=cv2.INTER_AREA)
    cost = (cost + 14 * np.maximum(gap - .25, 0)).astype(np.float32) * CELL_MM
    cost[gap > WALL] = 9
    hidden = cv2.resize(bare.astype(np.float32), shape, interpolation=cv2.INTER_AREA) < .5
    cost[hidden] = 9
    r = HOLE_MM / CELL_MM
    at = [((x * k + origin[0]) * kx, (y * k + origin[1]) * ky) for x, y in seeds]
    owner = np.full(lane.shape, -1, np.int32)
    spent = np.full(lane.shape, np.inf, np.float32)
    heap, before = [], {}
    h, w = lane.shape
    for i, (cx, cy) in enumerate(at):
        for y in range(max(0, int(cy - r)), min(h, int(cy + r) + 2)):
            for x in range(max(0, int(cx - r)), min(w, int(cx + r) + 2)):
                away = (x - cx) ** 2 + (y - cy) ** 2
                if away <= r * r and (away <= r * r / 3 or gap[y, x] < WALL) and (owner[y, x] < 0 or away < (x - at[owner[y, x]][0]) ** 2 + (y - at[owner[y, x]][1]) ** 2):
                    owner[y, x], spent[y, x] = i, 0
    for i, size in (sizes or {}).items():             # a pad is copper all over
        half = [(size[0] / 2 + PAD_ROUND_MM) * k * kx, (size[1] / 2 + PAD_ROUND_MM) * k * ky]
        (x0, x1), (y0, y1) = ((max(0, int(c - r)), int(c + r) + 1) for c, r in zip(at[i], half))
        piece = owner[y0:y1, x0:x1]
        spent[y0:y1, x0:x1][piece < 0] = 0
        piece[piece < 0] = i
    for y, x in np.argwhere(owner >= 0).tolist():
        heap.append((0.0, y, x))
    joins: dict = {}
    steps = [(dy, dx, (dy * dy + dx * dx) ** .5) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if dy or dx]
    while heap:
        c, y, x = heapq.heappop(heap)
        if c > spent[y, x]:
            continue
        me = owner[y, x]
        for dy, dx, far in steps:
            v, u = y + dy, x + dx
            if not (0 <= v < h and 0 <= u < w):
                continue
            other = owner[v, u]
            if other >= 0 and other != me:
                pair, total = (min(me, other), max(me, other)), c + float(spent[v, u])
                if total < joins.get(pair, (2 * SPEND,))[0]:
                    joins[pair] = (total, (y, x), (v, u))
            new = c + float(cost[v, u]) * far
            if new < SPEND and new < spent[v, u]:
                spent[v, u], owner[v, u], before[(v, u)] = new, me, (y, x)
                heapq.heappush(heap, (new, v, u))

    def back(p):
        way = [p]
        while p in before:
            p = before[p]
            way.append(p)
        return way
    if ends is not None:                              # where a front runs along a lane into something hidden
        # the lane itself is lost a little before, where the filters already see what hides it
        away = cv2.distanceTransform((~hidden).astype(np.uint8), cv2.DIST_L2, 3)
        edge = (away > 0) & (away < NEARBY_MM / CELL_MM) & (spent > 0) & (spent < SPEND) & (lane > LANE)
        n, label = cv2.connectedComponents(edge.astype(np.uint8))
        spots: dict = {}
        for y, x in np.argwhere(edge).tolist():
            key = (int(label[y, x]), int(owner[y, x]))
            if key not in spots or away[y, x] < away[spots[key]]:
                spots[key] = (y, x)
        for (_, seed), p in spots.items():
            way = back(p)
            if len(way) * CELL_MM < .8:
                continue
            q = np.array(way[min(len(way) - 1, int(1.2 / CELL_MM))], float)
            d = np.array([(p[1] - q[1]) / kx, (p[0] - q[0]) / ky])
            near = np.array([(p[1] - at[seed][0]) / kx, (p[0] - at[seed][1]) / ky]) / k
            if np.hypot(*near) < .5 or not np.hypot(*d):
                continue
            ends.append({"seed": int(seed), "at": [(p[1] / kx - origin[0]) / k, (p[0] / ky - origin[1]) / k],
                         "way": (d / np.hypot(*d)).tolist()})
    out = []
    for (a, b), (total, one, two) in sorted(joins.items(), key=lambda j: j[1][0]):
        way = back(one)[::-1] + back(two)
        mm = [[(x / kx - origin[0]) / k, (y / ky - origin[1]) / k] for y, x in way]
        # vias side by side in a pour have no lane between them
        length = float(np.hypot(*np.diff(np.array(mm), axis=0).T).sum())
        on = [float(lane[p]) for p in way if spent[p] > 0]
        paid = np.convolve([float(cost[p]) if spent[p] > 0 else 0 for p in way], np.ones(int(.5 / CELL_MM)))
        if length > .3 and paid.max() <= JUMP and on and sum(v > LANE for v in on) >= SEEN * len(on):
            out.append({"a": int(a), "b": int(b), "cost": float(total), "jump": float(paid.max()), "length": length, "way": mm})
    return out


def _named(pins, face: _Face) -> dict[str, list[float]]:
    """Where each named pin is, from rows of evenly spaced pins."""
    out: dict = {}
    for i, row in enumerate(pins or []):
        where = f"Row {i + 1} of pins"
        if (not isinstance(row, dict) or set(row) - {"ref", "pins", "from", "to"}
                or not isinstance(row.get("pins"), list) or not row["pins"]):
            raise ToolInputError(f"{where} is not a row.", remedy='Give {"ref": "J1", "pins": ["1", "3", ...], '
                                 '"from": [x, y], "to": [x, y]}: where the first and last pin are, in mm.')
        n, first = len(row["pins"]), row.get("from")
        last = row.get("to", first if n == 1 else None)
        if not board_model._numbers(first, 2) or not board_model._numbers(last, 2):
            raise ToolInputError(f"{where}: 'from' and 'to' must be [x, y] in mm.")
        for j, pin in enumerate(row["pins"]):
            name, t = f"{row.get('ref')}.{pin}", j / max(1, n - 1)
            at = [round(a + t * (b - a), 3) for a, b in zip(first, last)]
            if not board_model._is_endpoint(name):
                raise ToolInputError(f"{where}: {name!r} is not REF.PIN.")
            if name in out:
                raise ToolInputError(f"{where}: {name} is given twice.")
            if not _inside(face, *at):
                raise ToolInputError(f"{where}: {name} at {at} is outside the board, {face.size[0]} x {face.size[1]} mm.")
            out[name] = at
    return out


def _beyond(folder, report: dict, face: str):
    """Tells whether the other face shows a via at a point of this one; never, without that face or its place."""
    _, np = _cv()
    other = "front" if face == "back" else "back"
    if other not in report["faces"] or report["to_front"] is None:
        return lambda p: False
    turn = np.vstack([np.float64(report["to_front"]), [0, 0, 1]])
    if face == "front":
        turn = np.linalg.inv(turn)
    f = _Face(folder, report, other)
    holes = np.array(_holes(f, _print(f.img, f.k))).reshape(-1, 2)
    return lambda p: bool((np.hypot(*(holes - (turn @ [*p, 1])[:2]).T) <= BOTH_MM).any())


def _picture(face: _Face, nets: list[list[dict]]) -> bytes:
    """The face, dimmed, with each net in a colour and its number."""
    cv2, np = _cv()
    grey = cv2.cvtColor(face.img, cv2.COLOR_BGR2GRAY)
    img = cv2.cvtColor((grey * .6).astype(np.uint8), cv2.COLOR_GRAY2BGR)
    zoom = VIEW_PX / max(img.shape[:2])
    img = cv2.resize(img, None, fx=zoom, fy=zoom, interpolation=cv2.INTER_AREA if zoom < 1 else cv2.INTER_LINEAR)
    labels = []
    for n, joins in enumerate(nets, 1):
        hue = np.uint8([[[(n * 47) % 180, 230, 255]]])
        colour = tuple(int(v) for v in cv2.cvtColor(hue, cv2.COLOR_HSV2BGR)[0, 0])
        for j in joins:
            cv2.polylines(img, [np.round(face.px(j["way"]) * zoom).astype(np.int32)], False, colour, 2, cv2.LINE_AA)
        way = max(joins, key=lambda j: j["length"])["way"]
        labels.append((n, face.px([way[len(way) // 2]])[0] * zoom, colour))
    for n, at, colour in labels:
        for c, width in (((0, 0, 0), 4), (colour, 1)):
            cv2.putText(img, str(n), (int(at[0]) + 4, int(at[1]) + 5), cv2.FONT_HERSHEY_SIMPLEX, .55, c, width, cv2.LINE_AA)
    return cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()


def follow(face: _Face, ink, at: list, sizes: dict | None = None, crowded: bool = False) -> tuple[str, list[dict]]:
    """The joins between these points, on the channel that shows the gaps; tracks that vanish under a part included."""
    cv2, np = _cv()
    bare = _bare(face, ink)
    seen = bare.astype(np.float32) if crowded else None       # parts and print must not pass for gaps
    free = cv2.morphologyEx(bare.astype(np.uint8), cv2.MORPH_CLOSE, np.ones((int(.45 * face.k) | 1,) * 2, np.uint8)) > 0 if crowded else bare
    # no channel shows the gaps on every board: the right one is where the most track can be followed
    tried = []
    for channel, gaps in _gaps(face.img, face.k, bare, seen):
        ends: list = []
        joins = _spread(_lanes(gaps, face.k), gaps, free, at, face.k, face.origin, sizes, ends)
        tried.append((channel, joins, _under(ends, joins)))
    channel, joins, under = max(tried, key=lambda t: (sum(j["length"] for j in t[1]), len(t[2])))
    return channel, joins + under


def _under(ends: list[dict], joins: list[dict]) -> list[dict]:
    """Tracks that run into something hiding the board and come out opposite, in line: supposed to go straight on."""
    _, np = _cv()
    known, out, used = {(j["a"], j["b"]) for j in joins}, [], set()
    pairs = []
    for i, a in enumerate(ends):
        for j in range(i):
            b = ends[j]
            if a["seed"] == b["seed"]:
                continue
            gap = np.subtract(b["at"], a["at"])
            far = float(np.hypot(*gap))
            if not .4 < far < UNDER_MM or np.dot(a["way"], b["way"]) > -STRAIGHT:
                continue
            aside = max(abs(float(e["way"][0] * gap[1] - e["way"][1] * gap[0])) for e in (a, b))
            if aside <= ASIDE_MM and np.dot(a["way"], gap) > 0:
                pairs.append((aside, far, i, j))
    for _, far, i, j in sorted(pairs):                     # each end goes on to one other only
        a, b = ends[i], ends[j]
        key = (min(a["seed"], b["seed"]), max(a["seed"], b["seed"]))
        if i in used or j in used or key in known:
            continue
        used |= {i, j}
        known.add(key)
        out.append({"a": key[0], "b": key[1], "cost": SPEND, "jump": JUMP, "length": far, "presumed": True,
                    "way": [a["at"], b["at"]]})
    return out


def find(source: str, face: str = "back", path: str | None = None, pins: list[dict] | None = None) -> tuple[dict, bytes]:
    """The nets seen on one face; with a model, those that join named pins are saved as guesses."""
    _, np = _cv()
    folder, report = _report(source)
    f = _Face(folder, report, face)
    named = _named(pins, f)
    if path is not None:
        if not named:
            raise ToolInputError("Only joins between named pins can be saved in a model.",
                                 remedy="Give 'pins' too, or leave 'path' out.")
        layers = board_model._open(path)[1].get("board", {}).get("layers")
        if layers and layers > 2:
            raise ToolInputError(f"The model says this board has {layers} layers: photos cannot show the inner ones.",
                                 remedy="Measure with a multimeter and use import_continuity_table.")
    ink = _print(f.img, f.k)
    names = list(named)
    at = list(named.values())
    at += [h for h in _holes(f, ink) if all(np.hypot(h[0] - p[0], h[1] - p[1]) > .5 for p in named.values())]
    channel, joins = follow(f, ink, at)

    group = list(range(len(at)))

    def root(i: int) -> int:
        while group[i] != i:
            i = group[i]
        return i
    for j in joins:
        group[root(j["a"])] = root(j["b"])
    members: dict = {}
    for j in joins:
        members.setdefault(root(j["a"]), []).append(j)
    order = sorted(members.values(), key=lambda js: -sum(j["length"] for j in js))
    to_front = np.eye(2, 3) if face == "front" or report["to_front"] is None else np.float64(report["to_front"])
    listed, found = [], []
    beyond = _beyond(folder, report, face)
    for n, js in enumerate(order, 1):
        mine = sorted({i for j in js for i in (j["a"], j["b"])})
        ends = [names[i] for i in mine if i < len(names)]
        sure = round(max(.2, .8 - .6 * max(j["cost"] for j in js) / (2 * SPEND)), 2)
        vias = [i for i in mine if i >= len(names)]
        listed.append({"net": n, "pins": ends, "vias_mm": [[round(v, 1) for v in at[i]] for i in vias],
                       "vias_front_mm": [[round(float(v), 1) for v in to_front @ [*at[i], 1]] for i in vias],
                       "vias_on_both_mm": [[round(v, 1) for v in at[i]] for i in vias if beyond(at[i])],
                       "length_mm": round(sum(j["length"] for j in js), 1), "confidence": sure})
        if len(ends) > 1:
            p = f.px(np.concatenate([j["way"] for j in js]))
            proof = {"photo": f"{face}.png", "box": [round(float(v)) for v in (*np.maximum(p.min(0) - .5 * f.k, 0),
                                                                              *(p.max(0) + .5 * f.k))]}
            found += [{"a": ends[0], "b": e, "source": "photo", "confidence": sure, "evidence": proof} for e in ends[1:]]
    out = {"saved": False, "face": face, "gaps_are": channel, "holes_seen": len(at) - len(names), "nets": listed,
           "pins_without_a_track": [n for i, n in enumerate(names) if not any(i in (j["a"], j["b"]) for j in joins)]}
    if path is not None and found:
        done = board_model.update(path, {"connections": found})
        out.update({k: done[k] for k in ("saved", "path", "errors", "warnings", "kept_measured") if k in done})
    if face == "back" and report["to_front"] is None:
        for net in listed:
            del net["vias_front_mm"]
    out["limits"] = LIMITS
    return out, _picture(f, order)
