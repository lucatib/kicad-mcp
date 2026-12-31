"""import_easyeda: an EasyEDA Standard schematic (.json) and its board to one KiCad project.

The file is a list of rows, fields parted by "~", in units of 10 mil with y pointing down; a part's rows already stand
where the part is placed and turned. It holds no netlist, so the nets are read from the drawing by EasyEDA's rules:
wires join where one ends on another or at a junction, and equal names are one net on every sheet. The board does hold
its nets, written by EasyEDA itself: linking it checks the reading.
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from . import board_import, board_link
from .errors import ToolInputError
from .lcsc_import import PIN_TYPES, _f, _numbers, _pairs, _path_pieces
from .pdf import netnames, target
from .pdf.project import out_dir, place
from .pdf.reader import Page, Stroke, Text
from .pdf.recognise import Circuit, NetName, Part, Pin, SegIndex, seg_dist
from .pdf.to_kicad import UNIT

P = tuple[float, float]
MM = 0.254                        # one EasyEDA unit
GRIDS = (5.0, 2.5, 1.0, 0.5)      # units: the widest that keeps every net apart becomes KiCad's 50 mil
TOL = 0.05
MARGIN = 50.0
MAX_BOARD = 60_000_000            # bytes: larger .json files beside the schematic are not looked into
PRO = (".epro", ".eprj", ".epro2", ".zip", ".esch")


def convert(install, source: str | Path, output_dir: str | Path | None = None, project_name: str | None = None,
            overwrite: bool = False, mode: str = "auto", project: str | None = None,
            board: str | Path | bool | None = None) -> dict:
    src = Path(source).expanduser()
    if not src.is_file():
        raise ToolInputError(f"No EasyEDA schematic at {src}.", remedy="Pass the .json file EasyEDA Standard exports.")
    if src.suffix.lower() in PRO:
        raise ToolInputError(f"{src.name} is of EasyEDA Pro, whose schematics this reader does not know.",
                             remedy="import_board converts its board; for the schematic, export a PDF and use import_pdf.")
    adding = mode == "add" or bool(project)
    target.check(mode, project)
    pcb = board_link.asked_for(board, adding)
    if mode == "new":
        out_dir(src, output_dir, project_name, overwrite)
    sheets = [_Sheet(rows, k) for k, rows in enumerate(schematics(src), 1)]
    circuits, expected, given = to_circuits(sheets)
    if pcb is None and board is None and not adding:
        pcb = board_beside(src, {p.name for s in sheets for p in s.parts})
    words = dict(source=src, output_dir=output_dir, project_name=project_name, overwrite=overwrite, net_scope="global",
                 skipped=[], expected=expected,
                 extra={"limits": ["Buses are kept as drawing only: in EasyEDA too, nets connect by name.",
                                   "Rotated or mirrored parts get a library symbol of their own, drawn as they stand."]},
                 origin="an EasyEDA schematic",
                 check_note="KiCad's netlist of the written files against the one read from the drawing: EasyEDA stores none "
                            "in a schematic. The comparison with the board is the independent check.")
    no_footprints = "Footprints are not converted: EasyEDA's package name is in the EasyEDA_Package field."
    if pcb is None:
        words["extra"]["limits"].insert(0, no_footprints)
        return place(install, circuits, mode=mode, project=project, **words)
    now = board_link.final_designators(circuits, given)
    packaged = {p.name for s in sheets for p in s.parts if p.package}
    return board_link.write(install, circuits, pcb, asked=board is not None, on_board=now,
                            padless={now[name] for name in now if name not in packaged}, no_footprints=no_footprints, **words)


# the file ----------------------------------------------------------------------------
def _doc_type(data: dict) -> str:
    head = data.get("head")
    kind = head.get("docType") if isinstance(head, dict) else head.split("~")[0] if isinstance(head, str) else None
    return str(kind or data.get("docType") or "")


def _documents(data) -> list[dict]:
    """The drawings in a file: itself, the one it wraps in dataStr, or those of a project."""
    if isinstance(data, str):
        data = json.loads(data)
    if not isinstance(data, dict):
        return []
    if isinstance(data.get("shape"), list):
        return [data]
    inner = data.get("schematics") or [data[k] for k in ("dataStr", "result") if data.get(k)]
    return [d for one in inner for d in _documents(one)]


def schematics(src: Path) -> list[list[str]]:
    """The rows of each schematic sheet."""
    try:
        found = _documents(src.read_text(encoding="utf-8-sig"))
    except (ValueError, RecursionError) as exc:
        raise ToolInputError(f"{src.name} is not an EasyEDA file: {exc}.",
                             remedy="In EasyEDA Standard: File > Export > EasyEDA.") from exc
    sheets = [d["shape"] for d in found if _doc_type(d) in ("1", "")]
    if not sheets:
        board = any(_doc_type(d) == "3" for d in found)
        raise ToolInputError(f"{src.name} holds {'a board' if board else 'no schematic'}, not an EasyEDA schematic.",
                             remedy="Pass the schematic's .json with the board as board=, or use import_board for the board alone."
                             if board else "In EasyEDA Standard, open the schematic and use File > Export > EasyEDA.")
    return [[str(row) for row in rows] for rows in sheets]


def board_beside(src: Path, names: set[str]) -> Path | None:
    """The EasyEDA board in the schematic's folder that holds its parts: the two files' names say little."""
    best: list[tuple[float, Path]] = []
    for f in sorted(src.parent.glob("*.json")):
        if f == src or f.stat().st_size > MAX_BOARD:
            continue
        try:
            data = json.loads(f.read_bytes())
            if not isinstance(data, dict) or _doc_type(data) != "3":
                continue
            placed = board_import.easyeda_designators(data)
        except (ValueError, KeyError, TypeError, AttributeError, IndexError):
            continue
        alike = len(names & placed) / max(len(names | placed), 1)
        if alike >= 0.5:
            best.append((alike, f))
    best.sort(key=lambda b: -b[0])
    return best[0][1] if best and (len(best) == 1 or best[0][0] > best[1][0]) else None


# one sheet ---------------------------------------------------------------------------
@dataclass
class _Part:
    name: str                     # as EasyEDA has it, without the .2 of its second unit
    unit: int                     # 0 for a part in one piece
    value: str
    package: str
    art: list[Stroke]
    pins: list[Pin]
    numbered: bool
    fields: list[tuple[str, str, None]]
    ref_at: Text | None = None
    value_at: Text | None = None


@dataclass
class _Name:
    text: str
    kind: str                     # label, port or power
    spots: list[P]                # where it may join the net, the likeliest first
    art: list[Stroke] = field(default_factory=list)
    label: Text | None = None


def _text(text: str, x, y, turn, size: str, anchor: str) -> Text:
    """KiCad writes level or upwards, from the start: a text turned otherwise is written back from its far end."""
    em = (_numbers(size) or [9.0])[0] * 4 / 3            # points to units, which are the editor's pixels
    length = len(text) * em * 0.55
    turn = round(_f(turn) / 90) % 4 * 90                 # clockwise
    dx, dy = {0: (1, 0), 90: (0, 1), 180: (-1, 0), 270: (0, -1)}[turn]
    move = -{"middle": 0.5, "end": 1.0}.get(anchor, 0.0) + (turn in (90, 180))
    return Text(text, _f(x) + dx * length * move, _f(y) + dy * length * move, 0 if turn in (0, 180) else 90, em, length)


def _round(a: P, m: P, b: P) -> list[P]:
    """The arc through three points."""
    d = 2 * (a[0] * (m[1] - b[1]) + m[0] * (b[1] - a[1]) + b[0] * (a[1] - m[1]))
    if abs(d) < 1e-9:
        return [a, m, b]
    qa, qm, qb = (p[0] ** 2 + p[1] ** 2 for p in (a, m, b))
    cx = (qa * (m[1] - b[1]) + qm * (b[1] - a[1]) + qb * (a[1] - m[1])) / d
    cy = (qa * (b[0] - m[0]) + qm * (a[0] - b[0]) + qb * (m[0] - a[0])) / d
    r = math.dist(a, (cx, cy))
    ta, tm, tb = (math.atan2(p[1] - cy, p[0] - cx) for p in (a, m, b))
    sweep = (tb - ta) % (2 * math.pi)
    if (tm - ta) % (2 * math.pi) > sweep:
        sweep -= 2 * math.pi
    n = max(4, int(abs(sweep) / (math.pi / 12)))
    return [a, *((cx + r * math.cos(ta + sweep * k / n), cy + r * math.sin(ta + sweep * k / n)) for k in range(1, n)), b]


def drawing(row: str) -> list[Stroke] | None:
    """A shape's strokes, or None for a row that is not a shape."""
    f = row.split("~")
    f += [""] * (13 - len(f))

    def filled(fill: str, line: str) -> bool:             # a pale fill is a background, not ink
        return bool(fill) and fill.lower() != "none" and fill.lower() == line.lower()

    if f[0] in ("PL", "PG", "B"):
        pts = _pairs(f[1])
        if f[0] == "PG" and pts:
            pts.append(pts[0])
        ink = f[0] == "PG" and filled(f[5], f[2])
        return [Stroke(pts, 1.0, filled=ink, stroked=not ink)] if len(pts) > 1 else []
    if f[0] in ("PT", "A"):
        fill, line = (f[5], f[2]) if f[0] == "PT" else (f[6], f[3])
        out = []
        for piece in _path_pieces(f[1]):
            if piece[0] == "poly":
                ink = piece[2] and filled(fill, line)
                out.append(Stroke(list(piece[1]), 1.0, filled=ink, stroked=not ink))
            else:
                out.append(Stroke(_round(*piece[1:]), 1.0, curved=True))
        return out
    if f[0] == "R":
        x, y, w, h = (_f(f[k]) for k in (1, 2, 5, 6))
        ink = filled(f[10], f[7])
        return [Stroke([(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x, y)], 1.0, filled=ink, stroked=not ink)]
    if f[0] in ("E", "C"):
        x, y, rx = _f(f[1]), _f(f[2]), _f(f[3])
        ry = _f(f[4]) if f[0] == "E" else rx
        fill, line = (f[8], f[5]) if f[0] == "E" else (f[7], f[4])
        ink = filled(fill, line)
        return [Stroke([(x + rx * math.cos(k * math.pi / 12), y + ry * math.sin(k * math.pi / 12)) for k in range(25)], 1.0,
                       filled=ink, stroked=not ink, curved=True)]
    if f[0] == "BE":
        return [Stroke([(_f(f[2]), _f(f[3])), (_f(f[4]), _f(f[5]))], 1.0)]
    return None


def _pin(row: str) -> tuple[Pin, bool]:
    """A pin, and whether its number shows."""
    seg = [s.split("~") for s in row.split("^^")]
    head = seg[0] + [""] * (6 - len(seg[0]))
    dot = _pairs(" ".join(seg[1][:2])) if len(seg) > 1 else []
    at = dot[0] if dot else (_f(head[4]), _f(head[5]))
    path = [q for piece in _path_pieces(seg[2][0]) for q in (piece[1] if piece[0] == "poly" else piece[1:])] if len(seg) > 2 else []
    inner = max(path, key=lambda q: math.dist(q, at), default=at)

    def shown(k):
        s = seg[k] if len(seg) > k else []
        return (s[4] if len(s) > 4 else ""), bool(s) and s[0] == "1"

    (name, name_on), (number, number_on) = shown(3), shown(4)
    return Pin(at, inner, number or head[3], name if name_on else "", PIN_TYPES.get(head[2], "passive")), number_on


class _Sheet:
    def __init__(self, rows: list[str], number: int):
        self.number = number
        self.parts: list[_Part] = []
        self.names: list[_Name] = []
        self.wires: list[tuple[P, P]] = []
        self.junctions: list[P] = []
        self.no_connects: list[P] = []
        self.graphics: list[Stroke] = []
        self.notes: list[Text] = []
        self.warnings: list[dict] = []
        unknown: Counter = Counter()
        for row in rows:
            f = row.split("~")
            if f[0] == "LIB":
                self._part(row, unknown)
            elif f[0] == "W":
                pts = _pairs(f[1])
                self.wires += [(a, b) for a, b in zip(pts, pts[1:]) if a != b]
            elif f[0] == "J":
                self.junctions.append((_f(f[1]), _f(f[2])))
            elif f[0] == "O":
                self.no_connects.append((_f(f[1]), _f(f[2])))
            elif f[0] == "N" and len(f) > 5:
                f += [""] * (12 - len(f))
                if f[5]:
                    self.names.append(_Name(f[5], "label", [(_f(f[1]), _f(f[2]))],
                                            label=_text(f[5], f[8], f[9], f[3], f[11], f[7])))
            elif f[0] == "F":
                self._flag(row)
            elif f[0] == "T":
                if t := self._label(f):
                    self.notes.append(t)
            elif (strokes := drawing(row)) is not None:
                self.graphics += strokes
            elif f[0]:
                unknown[f[0]] += 1
        if unknown:
            self.warnings.append({"kind": "rows_not_understood", "types": dict(unknown)})

    @staticmethod
    def _label(f: list[str]) -> Text | None:
        f = f + [""] * (15 - len(f))
        return _text(f[12], f[2], f[3], f[4], f[7], f[14]) if f[12] and f[13] != "0" else None

    def _flag(self, row: str) -> None:
        seg = row.split("^^")
        head, mark = seg[0].split("~"), (seg[2] if len(seg) > 2 else "").split("~")
        mark += [""] * (9 - len(mark))
        if not mark[0] or len(head) < 4:
            self.warnings.append({"kind": "flag_without_a_name"})
            return
        spots = [*(_pairs(" ".join(seg[1].split("~")[:2]))), (_f(head[2]), _f(head[3]))]
        port = head[1].lower().endswith("netport")
        self.names.append(_Name(mark[0], "port" if port else "power", spots,
                                [] if port else [s for r in seg[3:] for s in drawing(r) or ()],
                                _text(mark[0], mark[2], mark[3], mark[4], mark[8], mark[5]) if mark[6] != "0" else None))

    def _part(self, row: str, unknown: Counter) -> None:
        head, *rows = row.split("#@$")
        h = head.split("~") + [""] * 4
        said = h[3].split("`")
        para = dict(zip(said[::2], said[1::2]))
        art, notes, pins, numbered = [], [], [], False
        marks: dict[str, tuple[str, Text | None]] = {}
        for r in rows:
            f = r.split("~")
            if f[0] == "P":
                pin, on = _pin(r)
                pins.append(pin)
                numbered |= on
            elif f[0] == "T":
                if f[1] in ("P", "N") and len(f) > 12:
                    marks[f[1]] = (f[12], self._label(f))
                elif t := self._label(f):
                    notes.append(t)
            elif (strokes := drawing(r)) is not None:
                art += strokes
            elif f[0]:
                unknown[f[0]] += 1
        package = "" if para.get("package", "").upper() in ("", "NONE") else para["package"]
        if not pins:                             # the sheet's frame, a logo
            self.graphics += art
            self.notes += notes + [t for _, t in marks.values() if t]
            return
        ref, ref_at = marks.get("P", ("", None))
        value, value_at = marks.get("N", (para.get("name", ""), None))
        unit = re.fullmatch(r"(.+)\.(\d+)", ref)
        fields = [("EasyEDA_Package", package)] if package else []
        code = para.get("Supplier Part", "")
        fields += [(k, v) for k, v in (("LCSC", code if re.fullmatch(r"C\d+", code) else ""), ("Manufacturer", para.get("Manufacturer")),
                                       ("Manufacturer Part", para.get("Manufacturer Part"))) if v and v != "?"]
        self.parts.append(_Part(unit[1] if unit else ref, int(unit[2]) if unit else 0, value, package, art, pins, numbered,
                                [(k, v, None) for k, v in fields], ref_at, value_at))
        self.notes += notes

    def joined(self, grid: float = 0.0) -> "_Joined":
        """What touches what; with a grid, as it would be with every joint moved onto it."""
        def snap(q: P) -> P:
            return (round(round(q[0] / grid) * grid, 3), round(round(q[1] / grid) * grid, 3)) if grid else \
                (round(q[0], 3), round(q[1], 3))
        return _Joined(self, snap)


class _Joined:
    def __init__(self, sheet: _Sheet, snap):
        self.up: dict = {}
        self.wires = [w for a, b in sheet.wires if (w := (snap(a), snap(b)))[0] != w[1]]
        near = _Near(self.wires)
        pins = [(k, n, snap(q.at)) for k, p in enumerate(sheet.parts) for n, q in enumerate(p.pins)]
        met = {at for *_, at in pins}
        for q in {*met, *(q for w in self.wires for q in w), *map(snap, sheet.junctions)}:
            for k in near(q):
                self.join(q, k)
        self.pins = {(k, n): self.find(at) for k, n, at in pins}
        self.names: list[tuple[_Name, P, object]] = []
        self.loose: list[_Name] = []
        for name in sheet.names:
            for q in map(snap, name.spots):
                if q in met or (on := near(q)):
                    if q not in met:
                        self.join(q, on[0])                  # over a crossing it names one wire, not both
                    self.names.append((name, q, self.find(q)))
                    break
            else:
                self.loose.append(name)
        self.pins = {k: self.find(v) for k, v in self.pins.items()}
        self.names = [(n, q, self.find(r)) for n, q, r in self.names]

    def find(self, a):
        while (b := self.up.get(a, a)) != a:
            self.up[a] = b = self.up.get(b, b)
            a = b
        return a

    def join(self, a, b) -> None:
        self.up[self.find(a)] = self.find(b)

    def groups(self) -> tuple:
        """The pins and names that are one net, to compare two readings of a sheet."""
        out = defaultdict(set)
        for k, r in self.pins.items():
            out[r].add(k)
        for n, _, r in self.names:
            out[r].add(n.text)
        return frozenset(map(frozenset, out.values())), len(self.loose)


class _Near:
    """The wires a point lies on, by number."""

    def __init__(self, wires):
        self.wires = wires
        self.index = SegIndex([(*w, k) for k, w in enumerate(wires)])

    def __call__(self, q: P) -> list[int]:
        return [k for a, b, k in self.index.near(q, TOL) if seg_dist(q, a, b) < TOL]


# all sheets --------------------------------------------------------------------------
def to_circuits(sheets: list[_Sheet]) -> tuple[list[Circuit], dict[str, set[tuple[str, str]]], dict[str, str]]:
    """The sheets as recognised pages, their netlist, and EasyEDA's designators -> those the parts were given."""
    sheets = [s for s in sheets if s.parts or s.wires]
    if not sheets:
        raise ToolInputError("The EasyEDA file holds no parts and no wires.")
    names = {p.name for s in sheets for p in s.parts}
    given, taken, changed = {}, set(names), []
    for name in sorted(names):
        ref = re.sub(r"[^A-Za-z0-9_$+\-]", "", name) or "U"
        if not ref[-1].isdigit():
            k = 1
            while f"{ref}{k}" in taken:
                k += 1
            ref = f"{ref}{k}"
        if ref != name:
            taken.add(ref)
            changed.append({"kind": "designator_changed", "was": name, "now": ref})
        given[name] = ref
    supplies = {n.text for s in sheets for n in s.names if n.kind != "label"}
    expected: dict[str, set[tuple[str, str]]] = defaultdict(set)
    named: dict[str, str] = {}                              # a name -> the first of those that share its net

    def first(name: str) -> str:
        while named.get(name, name) != name:
            name = named[name]
        return name

    circuits, nets = [], []
    for sheet in sheets:
        true = sheet.joined()
        grid = next((g for g in GRIDS if sheet.joined(g).groups() == true.groups()), GRIDS[-1])
        drawn = sheet.joined(grid)
        circuits.append(_circuit(sheet, drawn, grid, given, supplies))
        called = defaultdict(list)
        for n, _, root in true.names:
            called[root].append(n.text)
        for texts in called.values():
            for other in texts[1:]:
                a, b = sorted((first(texts[0]), first(other)))
                named[b] = a
        nets.append((sheet, true, called))
    count = 0
    for sheet, true, called in nets:
        by_root = defaultdict(set)
        for (k, n), root in true.pins.items():
            part = sheet.parts[k]
            by_root[root].add((given[part.name], part.pins[n].number))
        for root, pins in by_root.items():
            count += not called[root]
            expected[first(called[root][0]) if called[root] else f"N${count}"] |= pins
    circuits[0].warnings[:0] = changed
    return circuits, dict(expected), given


def _circuit(sheet: _Sheet, drawn: _Joined, grid: float, given: dict[str, str], supplies: set[str]) -> Circuit:
    """The sheet as a page in millimetres, a margin away from its corner."""
    pts = [q for w in drawn.wires for q in w] + [q.at for p in sheet.parts for q in p.pins] + \
          [q for s in [*sheet.graphics, *(s for p in sheet.parts for s in p.art)] for q in s.points]
    x0 = math.floor((min(q[0] for q in pts) - MARGIN) / grid) * grid
    y0 = math.floor((min(q[1] for q in pts) - MARGIN) / grid) * grid

    def mm(q: P) -> P:
        return round((q[0] - x0) * MM, 4), round((q[1] - y0) * MM, 4)

    def snapped(q: P) -> P:
        return mm((round(q[0] / grid) * grid, round(q[1] / grid) * grid))

    def strokes(art) -> list[Stroke]:
        return [Stroke([mm(q) for q in s.points], s.width * MM, filled=s.filled, stroked=s.stroked, curved=s.curved) for s in art]

    def text(t: Text | None) -> Text | None:
        return Text(t.text, *mm((t.x, t.y)), t.angle, t.size * MM, t.length * MM) if t else None

    far = mm((max(q[0] for q in pts) + MARGIN, max(q[1] for q in pts) + MARGIN))
    c = Circuit(Page(sheet.number, *far), grid * MM)
    c.warnings += sheet.warnings + [{"kind": "name_on_nothing", "name": n.text} for n in drawn.loose]
    for p in sheet.parts:
        ref = given[p.name]
        part = Part(strokes(p.art), [Pin(snapped(q.at), mm(q.inner), q.number, q.name, q.kind) for q in p.pins],
                    ref=f"{ref}{UNIT}{p.unit}" if p.unit else ref, value=p.value, ref_at=text(p.ref_at),
                    value_at=text(p.value_at) if p.value else None, numbered=p.numbered, fields=list(p.fields))
        c.parts.append(part)
    c.no_connects = [snapped(q) for q in sheet.no_connects]
    tol = TOL * MM
    wires_of, pins_of = defaultdict(list), defaultdict(list)
    for k, (a, b) in enumerate(drawn.wires):
        wires_of[drawn.find(k)].append((mm(a), mm(b)))
    for (k, n), root in drawn.pins.items():
        pins_of[root].append(c.parts[k].pins[n].at)
    for root in {**wires_of, **pins_of}:
        c.wires += wires_of[root]
        c.junctions += sorted(netnames.dots(wires_of[root], pins_of[root], tol))
    for n, q, root in drawn.names:
        at = mm(q)
        # a plain label is only its sheet's in KiCad, and a supply is everybody's: the same name must be of one kind
        kind = "port" if n.kind == "label" and n.text in supplies else n.kind
        c.names.append(NetName(n.text, at, kind, 0 if kind == "power" else netnames.outward(at, wires_of[root]),
                               art=strokes(n.art), text=text(n.label)))
    c.graphics = strokes(sheet.graphics)
    c.notes = [text(t) for t in sheet.notes]
    return c
