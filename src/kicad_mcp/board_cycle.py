"""From photos to schematic and board, one step at a time, with this server deciding the steps.

Each call takes the answer to the last question, checks it against the photos, saves it in the board
model, does by itself whatever needs no eyes, and gives the next question: one picture and what to read
on it, or what the person at the board has to do. Whatever is known is in the model; which pieces have
been read, and which photos were asked for, is in <model>.cycle.json beside it.
"""
from __future__ import annotations

import json
from pathlib import Path

from . import board_model, board_nets, board_pads, board_tracks, notify
from .board_photos import _cv
from .board_scan import _write_atomic
from .errors import ToolInputError

TILE_MM = 20.0
CELL_MM = 14.0           # a piece of the board on one question about vias
NEAR_MM = 3.0            # a pad this close to a via may be joined to it
ENOUGH = .4              # share of the front's pads with a track, below which its photo is not good enough
SAME_MM = .35
PRESUMED = .3            # confidence of a track supposed to go straight on under a part
SEEN_BY_EYE = .6
SAME = {                 # names that mean one net on nearly every board; supplies differ, so they are not here
    "GND": {"GND", "VSS", "VSSA", "AGND", "DGND"}, "SWDIO": {"SWDIO", "TMS"}, "SWCLK": {"SWCLK", "TCK", "SWDCLK"},
    "CANH": {"CANH"}, "CANL": {"CANL"}, "NRST": {"NRST"},
}
ANSWERS = ("parts", "pins", "joins", "names", "skip")
READ = ("List every part with a pad in this piece, fitted or not. For each: ref as printed (if it cannot be read, a "
        "letter and a number from 900: R901), package (0603, 0805, SOT-23, SOT-89, SOIC-8, LQFP-48, SMA... or a KiCad "
        "footprint Library:Name), at [x, y] of its middle off the grid, marking exactly as printed on it, vertical "
        "true for a two-pad part whose pads are one above the other, pin1 [x, y] for a part with 5 pins or more (its "
        "dot, notch or arrow), fitted false for empty pads, mpn when the marking tells it, function (Power, CAN...). "
        'Connectors and wire holes: package "THT", and each pin in "pins" as {"J1.1": {"at": [x, y], "name": "GND"}} with '
        "the name printed beside it. Read, do not guess.")
JOIN = ("White V numbers are vias whose track on the other face is known; yellow boxes are pads. For each via say the pad "
        'its copper goes to, "R13.2", when you can see it; null when you cannot. `near` lists the pads around it.')
CLOSE_UPS = ["The front's tracks cannot be read between its parts: closer photos are needed.",
             "Hold the phone square above the board, near enough that a quarter of it fills the picture, and take the "
             "four quarters, overlapping by a third (macro or 2x lens, 4K, flash off).",
             "For each quarter keep phone and board still and move a low lamp once round the board: tracks show as relief.",
             "Then tilt the phone about 25 degrees from each of the four sides, to see beside the tall parts."]


# --- what has been done ----------------------------------------------------------------


def _state_file(path: str) -> Path:
    p = board_model._file(path)
    return p.with_name(p.stem + ".cycle.json")


def _load(path: str) -> dict:
    try:
        state = json.loads(_state_file(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    return {"read": [], "skipped": [], "joins": {}, "asked": [], **(state if isinstance(state, dict) else {})}


def _store(path: str, state: dict) -> None:
    _write_atomic(_state_file(path), (json.dumps(state, indent=1) + "\n").encode())


def _tiles(report: dict) -> list[tuple[str, str, list[float]]]:
    """(name, face, box) of the pieces to read, the front first."""
    out = []
    for face in ("front", "back"):
        if face in report["faces"]:
            w, h = report["faces"][face]["size_mm"]
            # the back is mostly bare: what it has shows on a larger piece
            size = TILE_MM if face == "front" else 2 * TILE_MM
            nx, ny = max(1, round(w / size)), max(1, round(h / size))
            out += [(f"{face}-{r + 1}{'abcdefgh'[c % 8]}", face,
                     [max(0, c * w / nx - 1), max(0, r * h / ny - 1), min(w, (c + 1) * w / nx + 1), min(h, (r + 1) * h / ny + 1)])
                    for r in range(ny) for c in range(nx)]
    return [(n, f, [round(v, 1) for v in b]) for n, f, b in out]


# --- parts -----------------------------------------------------------------------------


def _side(face: str, at, turn):
    """A point read on a face's own picture, as seen from the front."""
    _, np = _cv()
    return [round(float(v), 2) for v in (at if face == "front" or turn is None else turn @ [*at, 1])]


def _overlap(one: dict, two: dict) -> bool:
    """Do pads of the two parts lie on each other by more than a sliver?"""
    a, b = ([box for boxes in part.values() for box in boxes] for part in (one, two))
    return any(min((p[2] + q[2]) / 2 - abs(p[0] - q[0]), (p[3] + q[3]) / 2 - abs(p[1] - q[1])) > .2 for p in a for q in b)


def _save_parts(index, folder, report, path: str, face: str, answer: dict) -> list[dict]:
    """Lay each part's footprint on the photo and save it with its pads. Returns what did not match."""
    _, np = _cv()
    rows, given = answer.get("parts") or [], answer.get("pins") or {}
    known = {"ref", "package", "at", "marking", "vertical", "pin1", "fitted", "mpn", "function"}
    if not isinstance(rows, list) or not all(isinstance(r, dict) and board_model._text(r.get("ref")) for r in rows):
        raise ToolInputError("'parts' must be a list of parts, each with a 'ref'.")
    for r in rows:
        if set(r) - known:
            raise ToolInputError(f"{r['ref']}: unknown field {sorted(set(r) - known)[0]!r}.", remedy=f"Known: {', '.join(sorted(known))}.")
        if not board_model._numbers(r.get("at"), 2) or r.get("pin1") is not None and not board_model._numbers(r["pin1"], 2):
            raise ToolInputError(f"{r['ref']}: 'at' (and 'pin1') must be [x, y] in mm.")
    if not isinstance(given, dict) or not all(board_model._is_endpoint(k) and isinstance(v, dict)
                                              and board_model._numbers(v.get("at"), 2) for k, v in given.items()):
        raise ToolInputError('\'pins\' must be like {"J1.1": {"at": [x, y], "name": "GND"}}.')
    turn = np.float64(report["to_front"]) if report["to_front"] is not None else None
    f = board_tracks._Face(folder, report, face)
    fitter = board_pads.Fitter(f, board_tracks._print(f.img, f.k)) if rows else None
    parts, pins, odd, fits = [], [], [], []
    for r in rows:
        part = {"ref": r["ref"], "package": str(r.get("package") or ""), "side": face, "marking_raw": str(r.get("marking") or ""),
                "position_mm": _side(face, r["at"], turn), "fitted": r.get("fitted") is not False}
        if r.get("function"):
            part["function"] = str(r["function"])
        if r.get("mpn"):
            part["candidates"] = [{"mpn": str(r["mpn"]), "confidence": .7}]
        parts.append(part)
        if part["package"].upper() == "THT" or any(k.startswith(r["ref"] + ".") for k in given):
            continue
        lib = board_pads.footprint_of(part["package"])
        if lib is None:
            odd.append({"ref": r["ref"], "why": f"no footprint for package {part['package']!r}: name one of KiCad's (search_footprints)"})
            continue
        try:
            pads = board_pads.library_pads(index, lib)
        except ToolInputError as exc:
            odd.append({"ref": r["ref"], "why": str(exc)})
            continue
        two = len(pads) == 2
        if len(pads) > 4 and r.get("pin1") is None:
            odd.append({"ref": r["ref"], "why": "say where pin 1 is ('pin1'): its pins cannot be numbered without"})
            continue
        how = (pads, np.array(r["at"], float), (90 if r.get("vertical") else 0) if two else None,
               np.array(r["pin1"], float) if r.get("pin1") else None)
        fits.append((r, part, how, fitter.fit(*how)))
    # neighbours alike can slide onto the same pads: those that did are held to where they were read
    clash = {i for i, a in enumerate(fits) for j, b in enumerate(fits) if i != j and _overlap(a[3][0], b[3][0])}
    for i, (r, part, how, fit) in enumerate(fits):
        laid, clear, turned, origin = fitter.fit(*how, shift=.2) if i in clash else fit
        fits[i] = (r, part, how, (laid, clear, turned, origin))
    for i, (r, part, how, (laid, clear, turned, origin)) in enumerate(fits):
        over = next((b[0]["ref"] for j, b in enumerate(fits) if j != i and _overlap(laid, b[3][0])), None)
        if over:
            odd.append({"ref": r["ref"], "why": f"its pads lie on those of {over}: read both places again"})
        pads = how[0]
        part.update(rotation=turned, position_mm=_side(face, origin, turn))
        if clear < board_pads.FITS and len(pads) < 20:
            odd.append({"ref": r["ref"], "why": f"its pads are not seen at {r['at']} (fit {clear}): check place, package and direction"})
        for number, boxes in laid.items():
            x, y, w, h = max(boxes, key=lambda b: b[2] * b[3])
            pins.append({"ref": r["ref"], "pin": number, "position_mm": _side(face, [x, y], turn), "size_mm": [w, h]})
    refs = {r["ref"] for r in rows}
    for k, v in given.items():
        ref, pin = board_model._split(k)
        if ref not in refs:
            refs.add(ref)
            parts.append({"ref": ref, "package": "THT", "side": face})
        pins.append({"ref": ref, "pin": pin, "position_mm": _side(face, v["at"], turn), "size_mm": [1.5, 1.5],
                     **({"name": str(v["name"])} if v.get("name") else {})})
    done = board_model.update(path, {"parts": parts, "pins": pins})
    if not done["saved"]:
        raise ToolInputError("Not saved: " + "; ".join(f"{e['where']}: {e['message']}" for e in done["errors"][:5]))
    return odd


def _through(model: dict) -> set[str]:
    return {p["ref"] for p in model["parts"] if (p.get("package") or "").upper() == "THT"}


def _boxes(model: dict, face: str, report: dict) -> dict[str, tuple]:
    """Each pin's pad on this face, in its own mm: (x, y, w, h)."""
    _, np = _cv()
    both, side = _through(model), {p["ref"]: p.get("side") or "front" for p in model["parts"]}
    turn = report["to_front"]
    out = {}
    for p in model["pins"]:
        if p.get("position_mm") and p["ref"] in side and (side[p["ref"]] == face or p["ref"] in both):
            at = np.array(p["position_mm"], float)
            if face == "back" and turn is not None:
                m = np.float64(turn)
                at = np.linalg.solve(m[:, :2], at - m[:, 2])
            out[f"{p['ref']}.{p['pin']}"] = (*at.tolist(), *(p.get("size_mm") or [.8, .8]))
    return out


# --- tracks ----------------------------------------------------------------------------


def _trace(folder, report, model: dict, state: dict) -> None:
    """Follow the tracks of both faces. Vias are those of the face with fewer parts, where they are sure."""
    _, np = _cv()
    turn = np.vstack([np.float64(report["to_front"]), [0, 0, 1]]) if report["to_front"] is not None else np.eye(3)
    count = {f: sum((p.get("side") or "front") == f for p in model["parts"]) for f in report["faces"]}
    clean = min(report["faces"], key=lambda f: (count[f], f == "front"))
    vias, edges, share = [], [], {}
    for face in sorted(report["faces"], key=lambda f: f != clean):
        f = board_tracks._Face(folder, report, face)
        ink = board_tracks._print(f.img, f.k)
        pads = _boxes(model, face, report)
        there = np.linalg.inv(turn) if face == "back" else np.eye(3)
        if face == clean:
            vias = [(np.linalg.inv(there) @ [*h, 1])[:2].round(2).tolist() for h in board_nets._holes(f, ink)]
        names, at, sizes = list(pads), [list(b[:2]) for b in pads.values()], {i: b[2:] for i, b in enumerate(pads.values())}
        for n, v in enumerate(vias):
            p = (there @ [*v, 1])[:2]
            if board_tracks._inside(f, *p) and all(abs(p[0] - b[0]) > b[2] / 2 + .1 or abs(p[1] - b[1]) > b[3] / 2 + .1
                                                    for b in pads.values()):
                names.append(f"V{n + 1}")
                at.append(p.tolist())
        joins = board_nets.follow(f, ink, at, sizes, crowded=face != clean)[1]
        smd = {i for i in range(len(pads))}
        on = {i for j in joins for i in (j["a"], j["b"])} & smd
        share[face] = round(len(on) / len(smd), 2) if smd else None
        if face == clean or (share[face] or 0) >= ENOUGH:
            for j in joins:
                sure = PRESUMED if j.get("presumed") else max(.2, .8 - .6 * j["cost"] / (2 * board_nets.SPEND))
                edges.append({"a": names[j["a"]], "b": names[j["b"]], "face": face, "confidence": round(sure, 2),
                              **({"presumed": True} if j.get("presumed") else {}),
                              "way": [[round(v, 2) for v in q] for q in j["way"][::4] + j["way"][-1:]]})
    state.update(vias={f"V{n + 1}": v for n, v in enumerate(vias)}, edges=edges, share=share, clean=clean, turn=report["to_front"])


def _nets(state: dict) -> list[dict]:
    """Pins and vias joined by the tracks followed and by what was read by eye."""
    up: dict = {}

    def root(k):
        up.setdefault(k, k)
        while up[k] != k:
            k = up[k]
        return k
    links = [(e["a"], e["b"], e["confidence"], e.get("presumed", False)) for e in state.get("edges", [])]
    links += [(v, p, SEEN_BY_EYE, False) for v, p in state["joins"].items() if p]
    for a, b, *_ in links:
        up[root(a)] = root(b)
    out: dict = {}
    for k in list(up):
        out.setdefault(root(k), {"pins": [], "vias": [], "confidence": 1.0, "presumed": False})["vias" if k in state["vias"] else "pins"].append(k)
    for a, _, sure, presumed in links:
        net = out[root(a)]
        net["confidence"], net["presumed"] = min(net["confidence"], sure), net["presumed"] or presumed
    return list(out.values())


def _save_nets(path: str, state: dict) -> int:
    """The connections the nets make, in place of those of the last time."""
    model = board_model._open(path)[1]
    present = {tuple(sorted((c["a"], c["b"]))) for c in model["connections"] if c["source"] == "photo"}
    old = [f"{a} - {b}" for a, b in state.get("saved", []) if tuple(sorted((a, b))) in present]
    if old:
        board_model.update(path, remove=old)
    rows = []
    for net in _nets(state):
        rows += [{"a": net["pins"][0], "b": p, "source": "photo", "confidence": net["confidence"]} for p in net["pins"][1:]]
    if rows:
        board_model.update(path, {"connections": rows})
    state["saved"] = [[r["a"], r["b"]] for r in rows]
    return len(rows)


# --- the questions ---------------------------------------------------------------------


def _via_question(folder, report, model, state):
    """The piece of the crowded face with most vias waiting for their pad."""
    cv2, np = _cv()
    face = "front" if state["clean"] == "back" else "back"
    if face not in report["faces"]:
        return None
    turn = np.vstack([np.float64(report["to_front"]), [0, 0, 1]])
    there = np.linalg.inv(turn) if face == "back" else np.eye(3)
    waiting = {}
    for net in _nets(state):
        for v in net["vias"]:
            if v not in state["joins"]:
                waiting[v] = (there @ [*state["vias"][v], 1])[:2]
    if not waiting:
        return None
    cells: dict = {}
    for v, p in waiting.items():
        cells.setdefault((int(p[0] // CELL_MM), int(p[1] // CELL_MM)), []).append(v)
    (cx, cy), ask = max(cells.items(), key=lambda c: len(c[1]))
    w, h = report["faces"][face]["size_mm"]
    box = [max(0, cx * CELL_MM - 1.5), max(0, cy * CELL_MM - 1.5), min(w, (cx + 1) * CELL_MM + 1.5), min(h, (cy + 1) * CELL_MM + 1.5)]
    _, jpeg = board_tracks.view(str(folder), face, box)
    img = cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR)
    z = img.shape[1] / (box[2] - box[0])
    pads = _boxes(model, face, report)

    def put(text, x, y, colour, size):
        for c, t in (((0, 0, 0), 3), (colour, 1)):
            cv2.putText(img, text, (int(x), int(y)), cv2.FONT_HERSHEY_SIMPLEX, size, c, t, cv2.LINE_AA)
    for name, (x, y, a, b) in pads.items():
        if box[0] < x < box[2] and box[1] < y < box[3]:
            p, q = ((int((x + s * a / 2 - box[0]) * z), int((y + s * b / 2 - box[1]) * z)) for s in (-1, 1))
            cv2.rectangle(img, p, q, (0, 255, 255), 1)
            put(name, p[0], (p[1] + q[1]) / 2, (0, 255, 255), .4)
    near = {}
    for v in ask:
        x, y = waiting[v]
        c = (int((x - box[0]) * z), int((y - box[1]) * z))
        cv2.circle(img, c, int(.3 * z), (255, 255, 255), 2)
        put(v, c[0] + .3 * z, c[1], (255, 255, 255), .6)
        far = sorted((float(np.hypot(max(abs(x - b[0]) - b[2] / 2, 0), max(abs(y - b[1]) - b[3] / 2, 0))), n) for n, b in pads.items())
        near[v] = [n for d, n in far[:4] if d < NEAR_MM]
    return {"step": "vias", "do": JOIN, "face": face, "near": near, "left": len(waiting) - len(ask),
            "answer": {"joins": {ask[0]: "REF.PIN or null"}}}, cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 88])[1].tobytes()


def _unnamed(model: dict) -> dict[str, dict]:
    """Fitted parts of three pins or more, whose pins have no names yet."""
    pins: dict = {}
    for p in model["pins"]:
        pins.setdefault(p["ref"], []).append(p)
    return {p["ref"]: {"part": (p.get("candidates") or [{}])[0].get("mpn") or p.get("marking_raw"),
                       "pins": [q["pin"] for q in pins[p["ref"]]]}
            for p in model["parts"] if p.get("fitted", True) and len(pins.get(p["ref"], [])) > 2
            and p["ref"] not in _through(model) and not any(q.get("name") for q in pins[p["ref"]])}


def _by_name(path: str) -> int:
    """Give pins whose printed or datasheet names mean the same net that net's name; the report lists them apart."""
    model = board_model._open(path)[1]
    found: dict = {}
    fitted = {p["ref"] for p in model["parts"] if p.get("fitted", True)}
    for p in model["pins"]:
        words = {w.replace("-", "").replace("_", "").upper() for w in (p.get("name") or "").split("/")}
        net = next((n for n, same in SAME.items() if words & same), None)
        if net and not p.get("net") and p["ref"] in fitted:
            found.setdefault(net, []).append({"ref": p["ref"], "pin": p["pin"], "net": net})
    rows = [r for rs in found.values() if len({r["ref"] for r in rs}) > 1 for r in rs]
    if rows:
        board_model.update(path, {"pins": rows})
    return len(rows)


def _take(index, folder, report, path: str, state: dict, answer: dict) -> list[dict]:
    """Check an answer and save it."""
    if not isinstance(answer, dict) or not answer or set(answer) - {"tile", *ANSWERS}:
        raise ToolInputError("The answer is not one this step can use.", remedy="Give the fields shown in the step's `answer`.")
    odd: list = []
    if {"parts", "pins"} & set(answer):
        tiles = {n: f for n, f, _ in _tiles(report)}
        if answer.get("tile") not in tiles:
            raise ToolInputError(f"'tile' must be one of {', '.join(tiles)}.")
        odd = _save_parts(index, folder, report, path, tiles[answer["tile"]], answer)
        state["read"] = sorted({*state["read"], answer["tile"]})
        state.pop("traced", None)
    model = board_model._open(path)[1]
    pins = {f"{p['ref']}.{p['pin']}" for p in model["pins"]}
    joins = answer.get("joins") or {}
    wrong = [v for v, p in joins.items() if v not in state.get("vias", {}) or p is not None and p not in pins]
    if wrong:
        raise ToolInputError(f"No such via or pin: {wrong[0]} - {joins[wrong[0]]}.")
    state["joins"].update(joins)
    names = answer.get("names") or {}
    rows = [{"ref": ref, "pin": str(pin), "name": str(name)} for ref, given in names.items() for pin, name in given.items()]
    unknown = [r for r in rows if f"{r['ref']}.{r['pin']}" not in pins]
    if unknown:
        raise ToolInputError(f"No pin {unknown[0]['ref']}.{unknown[0]['pin']} in the model.")
    if rows:
        board_model.update(path, {"pins": rows})
    if answer.get("skip"):
        state["skipped"] = sorted({*state["skipped"], str(answer["skip"])})
    return odd


def advance(index, source: str, path: str, answer: dict | None = None) -> tuple[dict, bytes | None]:
    """Take the last answer, do what can be done alone, and give the next step."""
    try:
        folder, report = board_tracks._report(source)
    except ToolInputError:
        return {"step": "photos", "do": "Get both faces first: board_scan_guide, then prepare_board_photos; pass its output folder as `source`.",
                "tell_the_operator": ["Lay the board flat on a plain background, with a ruler beside it.",
                                      "Photograph each face square from above, in 4K, with a low lamp moved once round it."]}, None
    if not board_model._file(path).is_file():
        board_model.update(path, {"board": {"outline_mm": list(report["faces"][next(iter(report["faces"]))]["size_mm"])}})
    state = _load(path)
    odd = _take(index, folder, report, path, state, answer) if answer is not None else []
    out, picture = _next(folder, report, path, state)
    if odd:
        out["check_again"] = odd
    tiles = _tiles(report)
    out["progress"] = {"pieces_read": f"{len(set(state['read']) & {t[0] for t in tiles})} of {len(tiles)}",
                       **{k: v for k, v in board_model._counts(board_model._open(path)[1]).items() if k in ("parts", "pins", "connections")}}
    _store(path, state)
    return out, picture


def _next(folder, report, path: str, state: dict) -> tuple[dict, bytes | None]:
    for name, face, box in _tiles(report):
        if name not in state["read"]:
            _, picture = board_tracks.view(str(folder), face, box)
            model = board_model._open(path)[1]
            here = [p["ref"] for p in model["parts"] if p.get("position_mm") and p.get("side") == face
                    and box[0] < p["position_mm"][0] < box[2] and box[1] < p["position_mm"][1] < box[3]] if face == "front" else []
            return {"step": "read", "do": READ if not state["read"] else "Read this piece as the first one; leave out what `already_read` lists.", "tile": name, "face": face, "box_mm": box, "already_read": here,
                    "answer": {"tile": name, "parts": [{"ref": "R13", "package": "0603", "at": [11.4, 45.8], "marking": "104"}], "pins": {}}}, picture
    if "metal" not in state["skipped"] and "metal" not in state["asked"]:
        state["asked"].append("metal")
        f = board_tracks._Face(folder, report, "front") if "front" in report["faces"] else None
        if f is not None:
            left = board_pads.Fitter(f, board_tracks._print(f.img, f.k)).unexplained(_boxes(board_model._open(path)[1], "front", report).values())
            if left:
                return {"step": "missed", "do": "Metal the size of a pad that no part explains: [x, y, width, height]. Screws, shields and "
                        "cans are nothing; add with the same answer as `read` the parts missed, or skip.",
                        "metal_mm": left[:15], "answer": {"skip": "metal"}}, None
    model = board_model._open(path)[1]
    stamp = [str(folder), *(int((folder / f"{f}.png").stat().st_mtime) for f in report["faces"]), len(model["pins"])]
    if state.get("traced") != stamp:
        if model["board"].get("layers") and model["board"]["layers"] > 2:
            raise ToolInputError("The model says this board has inner layers: photos cannot show them.",
                                 remedy="Measure with a multimeter and use import_continuity_table.")
        _trace(folder, report, model, state)
        state.update(traced=stamp, joins={v: p for v, p in state["joins"].items() if v in state["vias"]})
    _save_nets(path, state)
    crowded = next((f for f in report["faces"] if f != state["clean"]), None)
    if crowded and (state["share"].get(crowded) or 0) < ENOUGH and "closeups" not in state["skipped"]:
        if "closeups" not in state["asked"]:
            state["asked"].append("closeups")
            notify.show("KiCad MCP: more photos needed", " ".join(CLOSE_UPS[:2]))
        return {"step": "closer_photos", "tell_the_operator": CLOSE_UPS, "tracks_found_at_pads": state["share"],
                "do": "Ask the operator now. Capture each quarter with capture_board_face (light_sweep_s 20), then "
                      "combine_board_photos with `onto` the present picture and detail 3, prepare_board_photos on the result, "
                      "and come back with its folder. If they cannot, skip: vias will be asked one piece at a time.",
                "answer": {"skip": "closeups"}}, None
    if "vias" not in state["skipped"] and report["to_front"] is not None:
        asked = _via_question(folder, report, model, state)
        if asked:
            return asked
    bare = _unnamed(board_model._open(path)[1])
    if bare and "names" not in state["skipped"]:
        some = dict(list(bare.items())[:12])
        return {"step": "names", "do": "Name the pins of these parts from their datasheets, by pin number, uses that matter here after a slash (PA13/SWDIO); leave out a part you cannot identify "
                "and skip when only such are left.", "parts": some, "answer": {"names": {next(iter(some)): {"1": "NAME"}}, "or": {"skip": "names"}}}, None
    _by_name(path)
    checked = board_model.check_file(path)
    if checked["to_measure"] and "measure" not in state["asked"]:
        state["asked"].append("measure")
        return {"step": "measure", "tell_the_operator": ["Board unpowered, multimeter on continuity: check these pairs, least certain first."],
                "pairs": [[c["a"], c["b"], c.get("confidence")] for c in checked["to_measure"][:20]], "left": max(0, len(checked["to_measure"]) - 20),
                "do": "Save readings with update_board_model (source continuity) or import_continuity_table. Or go on: call again with no answer.",
                "answer": None}, None
    joined = {p for c in board_model._open(path)[1]["connections"] for p in (c["a"], c["b"])}
    pins = [f"{p['ref']}.{p['pin']}" for p in board_model._open(path)[1]["pins"]]
    return {"step": "draw", "do": "Call generate_schematic_from_model, then generate_board_from_model. Tell the user how much is a guess, and "
            "that pins without a connection are unknown, not unconnected, and that pins on one net by name only are supposed to be joined.", "pins_joined": len(joined & set(pins)), "pins": len(pins),
            "errors": checked["errors"], "answer": None}, None
