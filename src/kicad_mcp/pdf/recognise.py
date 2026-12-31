"""From marks on a page to a circuit: parts with pins, wires, junctions, net names.

A PDF has no parts or nets, only strokes and text, and every CAD system draws
its symbols its own way. What they share is used here instead of any one
program's style:

* wires and pins are straight strokes whose ends lie on one grid, which is
  measured from the page;
* a symbol body is whatever is drawn off that grid, curved, slanted or closed;
* a part is joined to the circuit only where a grid stroke ends on its body;
* a body with one contact and a name but no designator names its net (a supply
  or ground symbol, a port).

Colour, when the drawing has it, only settles which strokes are wires.
"""

from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace

import numpy as np

from .reader import Page, Stroke, Text
from .realign import realign

P = tuple[float, float]

PREFIXES = set("ANT AE BAT BT BZ CF CN CON CR C DS D E FB FD FID F G H IC IR JP J K LED LS L MOD MOS MK MP M NT OSC PCB PS P Q RN "
               "RP RT RV RR R SV SW S TP TR T U VR VD VT V W XTAL X XA XB XC XD XT Y ZD Z".split())
REF = re.compile(r"(?!(?:V(?:CC|DD|SS|EE)|A?GND)\d)(?:[A-Z]{1,4}|U\$)\d{1,4}(?:-?[A-Z])?")   # not VDD33, a supply
QUANTITY = re.compile(r"(?i)(NC|DNP|DNI|[\d.,]+\s*(?:[pnuµμmkKMGR]?\s*(?:F|H|R|Ω|ohms?|Hz)?)(?:\d+)?(?:[/@,\s].*)?)")
RAIL = re.compile(r"[+-]\d*V\w*|[+-]\d|\d+V\d*$|V(?:CC|DD|IN|BAT|REF)\w*$")
CASES = {"0201", "0402", "0603", "0805", "1206", "1210", "1812", "2010", "2512"}         # sizes of chip parts, no values
NUMBER = re.compile(r"[A-Z]{0,2}\d{1,3}|[A-Z]")


class NotASchematic(Exception):
    """The page has no wires to read."""


GROUND = re.compile(r"(?i)gnd|vss|earth|ground|chassis")
FOOTPRINT = re.compile(r"[\w .+-]+:[\w .,+()-]+")        # "Library:Name", as KiCad prints it


@dataclass
class Pin:
    at: P                 # where a wire joins it
    inner: P              # where it meets the body
    number: str = ""
    name: str = ""
    kind: str = "passive"  # KiCad's electrical type: "no_connect" for a pin named NC that nothing joins
    invented: bool = False  # the page gives no number, or gives it twice: this one (X1, X2, ...) stands in for it


@dataclass
class Part:
    art: list[Stroke]
    pins: list[Pin] = field(default_factory=list)
    ref: str = ""
    value: str = ""
    kind: str = ""        # R, C, L, box or "" when only the outline is known
    ref_at: Text | None = None
    value_at: Text | None = None
    numbered: bool = True  # False when the page shows no pin numbers
    fields: list[tuple[str, str, Text | None]] = field(default_factory=list)  # more fields; hidden without a Text
    footprint: str = ""  # library:name, when the source has one
    name_text: int | None = None  # the text already chosen as its net's name, for a symbol split off a stack

    @property
    def box(self):
        bs = [s.box for s in self.art]
        return min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs)


@dataclass
class NetName:
    name: str
    at: P
    kind: str             # "label", "power" or "port"
    angle: int = 0
    art: list[Stroke] = field(default_factory=list)
    text: Text | None = None


@dataclass
class Circuit:
    page: Page
    grid: float
    parts: list[Part] = field(default_factory=list)
    wires: list[tuple[P, P]] = field(default_factory=list)
    junctions: list[P] = field(default_factory=list)
    names: list[NetName] = field(default_factory=list)
    no_connects: list[P] = field(default_factory=list)
    wires_by: str = ""    # what told the wires, when it was neither colour nor grid
    graphics: list[Stroke] = field(default_factory=list)
    notes: list[Text] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    origin: P = (0.0, 0.0)
    buses: list[tuple[P, P]] = field(default_factory=list)
    bus_entries: list[tuple[P, P]] = field(default_factory=list)                   # (on the bus, at the wire's end)
    bus_names: list[tuple[str, P, Text]] = field(default_factory=list)             # as KiCad writes them: D[0..7]
    wire_color: tuple | None = None                # the wires' own colour, when the page shows they have one


# --- geometry -------------------------------------------------------------------------


def seg_dist(p: P, a: P, b: P) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    n = dx * dx + dy * dy
    t = 0.0 if n == 0 else max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / n))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


class SegIndex:
    """Segments, for asking which may lie within a distance of a point without measuring every one.

    near() is a bounding-box test, never stricter than the distance itself: a segment it leaves out
    is farther than `tol` from the point, so seg_dist need only be taken on the ones it returns."""

    def __init__(self, segments):
        self.segments = list(segments)
        a = np.array([s[0] for s in self.segments], float).reshape(-1, 2)
        b = np.array([s[1] for s in self.segments], float).reshape(-1, 2)
        self.lo, self.hi = np.minimum(a, b), np.maximum(a, b)

    def near(self, p: P, tol: float) -> list:
        t = tol * 1.001 + 1e-9
        hit = (self.lo[:, 0] - t <= p[0]) & (p[0] <= self.hi[:, 0] + t) \
            & (self.lo[:, 1] - t <= p[1]) & (p[1] <= self.hi[:, 1] + t)
        return [self.segments[k] for k in np.flatnonzero(hit)]


class _Near:
    """Points with a value each, for asking for the values of those less than `reach` from a point."""

    def __init__(self, items, reach: float):
        self.reach, self.cells = reach, defaultdict(list)
        for p, value in items:
            self.cells[math.floor(p[0] / reach), math.floor(p[1] / reach)].append((p, value))

    def near(self, p: P) -> list:
        x, y = math.floor(p[0] / self.reach), math.floor(p[1] / self.reach)
        return [v for i in (x - 1, x, x + 1) for j in (y - 1, y, y + 1)
                for q, v in self.cells.get((i, j), ()) if math.dist(p, q) < self.reach]


def stroke_dist(p: P, s: Stroke) -> float:
    return min(seg_dist(p, a, b) for a, b in zip(s.points, s.points[1:]))


def box_dist(p: P, b) -> float:
    return math.hypot(max(b[0] - p[0], 0, p[0] - b[2]), max(b[1] - p[1], 0, p[1] - b[3]))


def box_gap(a, b) -> float:
    return math.hypot(max(a[0] - b[2], 0, b[0] - a[2]), max(a[1] - b[3], 0, b[1] - a[3]))


def inside(p: P, b, eps: float = 0.0) -> bool:
    return b[0] - eps <= p[0] <= b[2] + eps and b[1] - eps <= p[1] <= b[3] + eps


def box_in(a, b, eps: float = 0.05) -> bool:
    return b[0] - eps <= a[0] and b[1] - eps <= a[1] and a[2] <= b[2] + eps and a[3] <= b[3] + eps


def bounds(strokes: list[Stroke]):
    bs = [s.box for s in strokes]
    return min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs)


# 10K, 0R, 4.7K, 2K2, 100NF, 10uF: printed over a wire it is still a part's value, and would join every such wire
PART_VALUE = re.compile(r"(?i)(?:\d+-(?=\d+[UNPµ]F))?\d+(?:\.\d+)?(?:[RK]\d*|M?OHM|KOHM|[UNPµ]F\d*|(?<=\d\d)[UNP]\d*|[MUNµ]H)(?:/\d+(?:\.\d+)?V|[,/]?\d+%)?")
BUS_NAME = re.compile(r"([^\s\[\](){}]+)[\[(](\d+)(?::|\.\.+|-)(\d+)[\])]")


def bus_name(text: str) -> str | None:
    """DATA[0:31], DB[15..0] and A(0..7) as KiCad names a bus: DATA[0..31]; None for a name that is no bus."""
    m = BUS_NAME.fullmatch(text)
    if not m or m[2] == m[3]:
        return None
    low, high = sorted((int(m[2]), int(m[3])))
    return f"{m[1]}[{low}..{high}]"


def _bus_size(name: str) -> int:
    low, high = name[name.rindex("[") + 1:-1].split("..")
    return int(high) - int(low)


def straight(s: Stroke) -> bool:
    return all(abs(a[0] - b[0]) < 0.02 or abs(a[1] - b[1]) < 0.02 for a, b in zip(s.points, s.points[1:]))


def is_rect(s: Stroke) -> bool:
    return s.closed and not s.curved and len(s.points) == 5 and straight(s)


def find_grid(points: list[P]) -> tuple[float, float, float]:
    """The pitch and offsets most of `points` lie on: (pitch, x0, y0), in page mm."""
    xs, ys = np.array([p[0] for p in points]), np.array([p[1] for p in points])
    pitches = np.arange(0.4, 4.0, 0.0005)
    # How sharply each axis repeats at a pitch: 1 when every coordinate agrees modulo the pitch.
    # Drawings repeat coordinates (every wire end, every pin on a row): each distinct value is
    # weighed by how often it occurs, so thousands of points cost what a few hundred do.
    turns = 2j * np.pi / pitches[:, None]

    def agreement(v):
        values, counts = np.unique(v, return_counts=True)
        return abs(np.exp(turns * values) @ counts) / len(v)

    strength = np.minimum(agreement(xs), agreement(ys))
    # A grid's halves and thirds repeat as sharply as the grid itself, so the largest pitch wins.
    good = np.flatnonzero(strength >= max(0.6, strength.max() - 0.12))
    if not len(good):
        good = np.array([int(strength.argmax())])
    top = good[good >= good[-1] - 60]
    pitch = float(pitches[top[strength[top].argmax()]])

    def offset(v):
        return float(np.angle(np.exp(2j * np.pi * v / pitch).mean()) / (2 * np.pi) * pitch)

    x0, y0 = offset(xs), offset(ys)
    # Parts placed on the half grid: a few points exactly halfway, too few to sway the measure above.
    half = pitch / 2
    if half >= pitches[0]:
        def off(v, step, at):
            r = (v - at) % step
            return np.minimum(r, step - r)
        tol = 0.04 * half
        on_half = (off(xs, half, x0) < tol) & (off(ys, half, y0) < tol)
        on_full = (off(xs, pitch, x0) < tol) & (off(ys, pitch, y0) < tol)
        if (on_half & ~on_full).sum() >= max(2, 0.02 * len(xs)):
            pitch = half
            x0, y0 = offset(xs), offset(ys)
    # The search steps by 0.0005 mm, which a few hundred steps across a large sheet add up to a miss:
    # fit pitch and offsets to the points that agree with them.
    for _ in range(3):
        kx, ky = np.round((xs - x0) / pitch), np.round((ys - y0) / pitch)
        fits = (abs(xs - x0 - kx * pitch) < 0.2 * pitch) & (abs(ys - y0 - ky * pitch) < 0.2 * pitch)
        if fits.sum() < 20:
            break
        a = np.zeros((2 * fits.sum(), 3))
        n = fits.sum()
        a[:n, 0], a[:n, 1], a[n:, 0], a[n:, 2] = kx[fits], 1, ky[fits], 1
        step, at_x, at_y = np.linalg.lstsq(a, np.concatenate([xs[fits], ys[fits]]), rcond=None)[0]
        if abs(step - pitch) > 0.002 * pitch:
            break
        pitch, x0, y0 = float(step), float(at_x), float(at_y)
    return pitch, x0 % pitch, y0 % pitch


class _Sets:
    def __init__(self, n: int):
        self.up = list(range(n))

    def find(self, a: int) -> int:
        while self.up[a] != a:
            self.up[a] = self.up[self.up[a]]
            a = self.up[a]
        return a

    def join(self, a: int, b: int) -> None:
        self.up[self.find(a)] = self.find(b)

    def groups(self) -> list[list[int]]:
        out = defaultdict(list)
        for i in range(len(self.up)):
            out[self.find(i)].append(i)
        return list(out.values())


def assign(cost: np.ndarray, skip: float | None = None) -> list[tuple[int, int]]:
    """Cheapest one-to-one pairing of rows with columns; inf pairs are never made.
    With `skip`, leaving a row alone costs that much instead of being the last resort."""
    if skip is not None and cost.size:
        alone = np.full((cost.shape[0],) * 2, np.inf)
        np.fill_diagonal(alone, skip)
        return [(r, c) for r, c in assign(np.hstack([cost, alone])) if c < cost.shape[1]]
    rows, cols = np.nonzero(np.isfinite(cost)) if cost.size else ((), ())
    sets = _Sets(cost.shape[0] + cost.shape[1])
    for r, c in zip(rows, cols):
        sets.join(int(r), cost.shape[0] + int(c))
    out = []
    for group in sets.groups():                                # independent groups, each small
        rs = [i for i in group if i < cost.shape[0]]
        cs = [i - cost.shape[0] for i in group if i >= cost.shape[0]]
        if rs and cs:
            out += [(rs[r], cs[c]) for r, c in _hungarian(cost[np.ix_(rs, cs)])]
    return out


def _hungarian(cost: np.ndarray) -> list[tuple[int, int]]:
    big = 1e6
    c = np.where(np.isfinite(cost), cost, big)
    flip = c.shape[0] > c.shape[1]
    if flip:
        c = c.T
    n, m = c.shape
    u, v = np.zeros(n + 1), np.zeros(m + 1)
    match, way = np.zeros(m + 1, int), np.zeros(m + 1, int)
    for i in range(1, n + 1):
        match[0] = i
        j0 = 0
        low = np.full(m + 1, np.inf)
        done = np.zeros(m + 1, bool)
        while True:
            done[j0] = True
            i0 = match[j0]
            cur = np.concatenate(([np.inf], c[i0 - 1] - u[i0] - v[1:]))
            better = ~done & (cur < low)
            low[better] = cur[better]
            way[better] = j0
            free = np.where(done, np.inf, low)
            j1 = int(free.argmin())
            delta = free[j1]
            u[match[done]] += delta
            v[done] -= delta
            low[~done] -= delta
            j0 = j1
            if match[j0] == 0:
                break
        while j0:
            j1 = way[j0]
            match[j0] = match[j1]
            j0 = j1
    pairs = [(int(match[j]) - 1, j - 1) for j in range(1, m + 1) if match[j]]
    return [(b, a) if flip else (a, b) for a, b in pairs if c[a, b] < big]


# --- recognition ----------------------------------------------------------------------


def recognise(page: Page, wire_color: tuple | None = None) -> Circuit:
    """`wire_color`: what the drawing's other pages use, for a page too bare to show it itself."""
    first = _Recogniser(page, wire_color)
    first.split()
    if first.wire_color is None:                               # by its grid alone: that has to be one for the page
        found = realign(page, (first.g, first.x0, first.y0))
        if found:
            return _Recogniser(found[0], None, found[1]).run()
    return _Recogniser(page, wire_color).run()


def recognise_pages(pages: list[Page]) -> list[Circuit | None]:
    """Every page (None: no schematic there). A drawing keeps its colours from sheet to sheet, so a page
    that does not tell its wires' colour, for want of junction dots, takes the one the others agree on."""
    def one(page, color=None):
        try:
            return recognise(page, color)
        except NotASchematic:
            return None

    def named(c):
        return len({p.ref for p in c.parts if p.ref and len(p.pins) > 1})

    out = [one(p) for p in pages]
    found = Counter(c.wire_color for c in out if c and c.wire_color is not None)
    if len(found) == 1:
        (color, _), = found.items()
        for k, (page, c) in enumerate(zip(pages, out)):
            if c and c.wire_color is None and sum(s.color == color and straight(s) for s in page.strokes) > 3:
                again = one(page, color)
                if again and named(again) >= named(c):         # the colour must not cost any part
                    out[k] = again
    return out


class _Recogniser:

    wire_color: tuple | None = None                            # None: no colour tells the wires
    phrases = False                                            # whether nets have names of several words
    step: float | None = None                                  # the grid, where `g` as a measure of distance is another
    def __init__(self, page: Page, wire_color: tuple | None = None, grid: tuple[float, float, float] | None = None):
        self.given = grid                       # (pitch, x0, y0) when it is known
        self.page = page
        self.hint = wire_color
        self.plates: dict[int, Stroke] = {}     # by id of the short stand-in of a capacitor's plate: the plate as drawn
        self.thick_boxes: list[Stroke] = []     # parts drawn as a box in thick lines
        self.pin_ends: list[P] = []             # where the pins of such capacitors end
        self.mates: dict[int, int] = {}         # and the other plate's stand-in
        self.leads: list = []
        self.wired: set = set()    # ends of the lines that are wires by their colour: connections, on the grid or not
        self.texts = []
        seen = set()
        for t in page.texts:                                   # some plotters print a field twice in one place
            key = (t.text, round(t.x, 1), round(t.y, 1), t.angle)
            if t.drawn and key not in seen:
                seen.add(key)
                self.texts.append(t)
        self.used: set[int] = set()

    def run(self) -> Circuit:
        self.split()
        self.overbars()
        self.crosses()
        self.grounds()
        self.pins_by_colour()
        self.cluster()
        self.contacts()
        for b in self.bodies:
            b.art = [self.plates.get(id(s), s) for s in b.art]
        self._recover_switches()
        self.buses()
        self.ports()
        self.designators()
        self.pin_texts()
        self.values()
        self.labels()
        self.finish()
        return self.out

    def snap(self, p: P) -> P:
        g = self.step or self.g
        return (round(round((p[0] - self.x0) / g) * g + self.x0, 4), round(round((p[1] - self.y0) / g) * g + self.y0, 4))

    def on_grid(self, p: P) -> bool:
        return math.dist(p, self.snap(p)) < 0.09 * (self.step or self.g) or (round(p[0], 2), round(p[1], 2)) in self.wired

    def split(self) -> None:
        """Strokes into grid strokes, leads (one end on the grid) and body marks."""
        page = self.page
        area = page.width * page.height
        dots, lines, art, slanted = [], [], [], []
        self.frames: list = []
        # Some plotters emit the page border as four independent paths.
        horizontal = [s for s in page.strokes if len(s.points) == 2 and
                      s.box[3] - s.box[1] < 0.02 and s.box[2] - s.box[0] > 0.8 * page.width]
        vertical = [s for s in page.strokes if len(s.points) == 2 and
                    s.box[2] - s.box[0] < 0.02 and s.box[3] - s.box[1] > 0.8 * page.height]
        border = set()
        for top in horizontal:
            for bottom in horizontal:
                x0, y0, x1, _ = top.box
                y1 = bottom.box[1]
                if y1 - y0 < 0.8 * page.height or max(abs(bottom.box[0] - x0), abs(bottom.box[2] - x1)) > 0.02:
                    continue
                sides = [next((s for s in vertical if max(abs(s.box[0] - x), abs(s.box[1] - y0),
                                                          abs(s.box[3] - y1)) < 0.02), None) for x in (x0, x1)]
                if all(s is not None for s in sides):
                    self.frames.append((x0, y0, x1, y1))
                    border.update(id(s) for s in [top, bottom, *sides])
        seen = set()
        for s in page.strokes:
            if id(s) in border:
                continue
            x0, y0, x1, y1 = s.box
            if math.hypot(x1 - x0, y1 - y0) < 0.01:
                continue
            key = tuple(sorted((round(p[0], 2), round(p[1], 2)) for p in s.points))
            if key in seen:
                continue
            seen.add(key)
            if is_rect(s) and (x1 - x0) * (y1 - y0) > 0.4 * area:
                self.frames.append(s.box)                      # the drawing's frame
                continue
            if s.filled and s.curved and s.closed and x1 - x0 < 2.5 and abs((x1 - x0) - (y1 - y0)) < 0.1:
                dots.append(s)
            elif s.closed or s.curved or s.filled:
                art.append(s)
            elif straight(s):
                lines.append(s)
            else:
                slanted.append(s)
        # The colour of the junction dots is the wires' colour, unless bodies share it. Some programs (OrCAD)
        # print the dots in a colour of their own: then it is the colour of the lines the dots sit on.
        self.wire_color = None
        if dots:
            color = Counter(s.color for s in dots).most_common(1)[0][0]
            index = SegIndex([(s.points[0], s.points[-1], s.color) for s in lines])
            centres_ = [((b[0] + b[2]) / 2, (b[1] + b[3]) / 2) for b in (d.box for d in dots)]
            under = Counter(c for m in centres_ for p, q, c in index.near(m, 0.1) if seg_dist(m, p, q) < 0.1)
            if not any(s.color == color for s in lines):
                if under:
                    (color, n), = under.most_common(1)
                    if n < 0.8 * sum(under.values()):
                        color = None
            elif sum(under.values()) >= 8 and under[color] < 0.1 * sum(under.values()):
                # Altium's dots are maroon, and so are its port outlines: the wires are what the dots sit on
                (most, n), = under.most_common(1)
                if n >= 0.8 * sum(under.values()):
                    color = most
            if not any(s.color == color for s in art if not s.filled) and any(s.color != color for s in lines):
                self.wire_color = color
        if self.wire_color is None and self.hint is not None:
            self.wire_color = self.hint
        slanted = self._entries_apart(slanted, lines)
        for s in slanted:
            (lines if s.color == self.wire_color or straight(s) else art).append(s)
        slanted = [s for s in slanted if not straight(s)]
        centres = [((s.box[0] + s.box[2]) / 2, (s.box[1] + s.box[3]) / 2) for s in dots]
        ends = [p for s in lines if self.wire_color in (None, s.color) for p in (s.points[0], s.points[-1])]
        if len(ends) < 2 and len(centres) < 2:
            raise NotASchematic
        meet = Counter((round(p[0], 2), round(p[1], 2)) for p in ends)
        joints = [p for p in ends if meet[(round(p[0], 2), round(p[1], 2))] > 1]   # wiring meets there, art rarely
        if self.wire_color is None and len(joints) >= 50:
            # no colour tells wires: where line ends meet is wiring; free ends are often body marks at a
            # fixed offset, and round marks need not be junctions
            grid_points = joints
        elif self.wire_color is None and len(centres) >= 30:
            ends, joints = centres, []                         # cleaner than strokes that may be body marks
            grid_points = centres * 5
        else:
            grid_points = ends + joints * 2 + centres * 4
        if len(grid_points) < 2:
            raise NotASchematic
        self.g, self.x0, self.y0 = self.given or find_grid(grid_points)
        g = self.g
        sizes = sorted(t.size for t in self.texts)
        if self.page.lettered and len(sizes) > 20 and sizes[len(sizes) // 2] > 1.6 * g:   # drawn to half steps: symbols are as large as ever
            self.step, self.g = g, 2 * g
        if self.wire_color is not None:
            self.wired = {(round(p[0], 2), round(p[1], 2)) for s in lines if s.color == self.wire_color for p in s.points}
        self.out = Circuit(page, g, origin=(self.x0, self.y0), wire_color=self.wire_color)
        g = self.g
        lines, cut = self._hairline_plates(lines) if self.wire_color is None else (lines, [])
        if self.wire_color is None:
            facing = self._plates_before_arcs(lines, art)
            lines = [s for s in lines if id(s) not in facing]
            art += facing.values()
        if self.pin_ends:
            self._wires_off_the_grid(lines, slanted + art, centres)
        self.dots = {self.snap(p) for p in centres if self.on_grid(p)}
        widths = Counter(round(s.width, 2) for s in lines)
        normal = widths.most_common(1)[0][0] if widths else 0.0

        # where colour tells the wires, a much thicker line of that colour is a bus, and the slanted lines
        # that end on it are its entries: as wires they would join all its members
        thick = Counter(round(s.width, 2) for s in lines if s.color == self.wire_color)
        thin = max(thick.most_common(1)[0][0], 0.05) if thick else 0.0
        buses = [s for s in lines if self.wire_color is not None and s.color == self.wire_color and s.width > 2.2 * thin]
        rails = self._rails(buses, lines, centres)
        buses = [s for s in buses if id(s) not in rails]
        trunk = SegIndex([q for s in buses for q in zip(s.points, s.points[1:])])

        reach = 0.1 * g + max((s.width for s in buses), default=0) / 2          # an entry may stop at the bus's edge

        def of_bus(s):
            return any(s is b for b in buses) or len(s.points) == 2 and s.color == self.wire_color \
                and abs(s.points[0][0] - s.points[1][0]) > 0.1 * g and abs(s.points[0][1] - s.points[1][1]) > 0.1 * g \
                and any(seg_dist(p, *q) < reach for p in s.points for q in trunk.near(p, reach))

        if buses:
            mine = [s for s in lines if of_bus(s)]
            lines = [s for s in lines if not of_bus(s)]
            self.out.graphics += self._draw_buses(buses, [s for s in mine if not any(s is b for b in buses)], lines, 1)[0]
        elif self.wire_color is None:
            wide = 2.2 * max(normal, 0.05)
            bold = [s for s in lines + slanted if s.width > wide and not s.closed and not s.filled]
            rails = self._rails(bold, lines + slanted, centres)
            bold = [s for s in bold if id(s) not in rails]
            slim = [s for s in slanted if s.width <= wide and len(s.points) == 2 and math.dist(*s.points) < 4 * g]
            left, taken = self._draw_buses(bold, slim, lines, 3) if bold else ([], set())
            lines = [s for s in lines if id(s) not in taken]
            art = [s for s in art if id(s) not in taken]

        if self.step:
            lines = self._runs_onto_grid(lines)
        self.cond: list[tuple[P, P, bool]] = []      # grid strokes: (a, b, surely a wire)
        self.leads: list[tuple[P, P]] = []           # (end on the grid, end on a body)
        self.art: list[Stroke] = list(self.thick_boxes)
        refs = [t.center for t in self.texts if REF.fullmatch(t.text)]
        for s in lines:
            sure = self.wire_color is not None and s.color == self.wire_color
            if self.wire_color is not None and not sure and len(s.points) > 3 and min(s.box[2] - s.box[0], s.box[3] - s.box[1]) > 40 * g \
                    and sum(inside(p, s.box) for p in refs) > 1:
                self.out.graphics.append(s)                    # three sides around a section of the sheet
                continue
            if not sure and not s.closed and len(s.points) == 4 and s.width > 1.5 * max(normal, 0.05) \
                    and max(s.box[2] - s.box[0], s.box[3] - s.box[1]) < 4 * g \
                    and math.dist(s.points[0], s.points[1]) < math.dist(s.points[1], s.points[2]) \
                    and abs(math.dist(s.points[0], s.points[3]) - math.dist(s.points[1], s.points[2])) < 0.1 * g:
                self.art.append(s)                             # an electrolytic capacitor's plate, bent round the other
                continue
            if s.width > 2.2 * max(normal, 0.05) and not sure and id(s) not in rails:
                long = max(s.box[2] - s.box[0], s.box[3] - s.box[1])
                if long > 40 * g or (long > 6 * g and all(self.on_grid(p) for p in s.points)):
                    self.out.graphics.append(s)                # a bus, or a divider between sections of the sheet
                else:
                    self.art.append(s)
                continue
            for a, b in zip(s.points, s.points[1:]):
                ga, gb = self.on_grid(a), self.on_grid(b)
                if self.pin_ends and ga and gb and math.dist(a, b) <= 0.5 * g and {(round(p[0], 2), round(p[1], 2)) for p in (a, b)} <= self.wired:
                    if self.snap(a) != self.snap(b):           # a small step in a wire
                        self.cond.append((self.snap(a), self.snap(b), sure))
                    continue
                if ga and gb and math.dist(a, b) > 0.5 * (self.step or g):
                    self.cond.append((self.snap(a), self.snap(b), sure))
                elif (ga or gb) and not sure and len(s.points) == 2:
                    end, inner = (a, b) if ga else (b, a)
                    at = self.snap(end)                        # a wire drawn off the grid moves onto it: so does its pin
                    self.leads.append((end if math.dist(end, at) < 0.09 * g else at, inner))
                elif math.dist(a, b) > 1e-3:
                    self.art.append(Stroke([a, b], s.width, s.color))
        self.art += art
        self._bars()
        self._pin_arrows()
        self._pentagons()
        self._outlines()
        self._dashes()
        self.art += cut                                        # after the rest: a row of plates looks like dashes

    def _runs_onto_grid(self, lines: list[Stroke]) -> list[Stroke]:
        """A stretch of wire between two corners that stands off the grid, its neighbours on it: moved to the
        nearest grid line where no other line runs, and its neighbours made to reach it."""
        g = self.step or self.g
        ends = defaultdict(list)
        for k, s in enumerate(lines):
            if len(s.points) == 2:
                for e, p in enumerate(s.points):
                    ends[round(p[0], 1), round(p[1], 1)].append((k, e))
        points = {k: list(s.points) for k, s in enumerate(lines) if len(s.points) == 2}
        for k, s in enumerate(lines):
            if len(s.points) != 2 or math.dist(*s.points) < 4 * g:
                continue
            (ax, ay), (bx, by) = s.points
            i = 0 if abs(ax - bx) < 0.02 else 1                # the coordinate that is the same all along
            if any(abs(self.snap(p)[1 - i] - p[1 - i]) > 0.09 * g for p in s.points) or abs(self.snap((ax, ay))[i] - s.points[0][i]) < 0.09 * g:
                continue
            turns = [[v for v in ends[round(p[0], 1), round(p[1], 1)] if v[0] != k] for p in s.points]
            if any(len(t) != 1 for t in turns):
                continue
            beside = [(lines[j].points[e], lines[j].points[1 - e], j, e) for (j, e), in turns]
            if any(abs(p[1 - i] - q[1 - i]) > 0.02 or math.dist(p, q) < 2 * g for p, q, _, _ in beside):
                continue
            at = s.points[0][i]
            low, high = sorted(p[1 - i] for p in s.points)
            near = self.snap((ax, ay))[i]
            for to in sorted((near - g, near, near + g), key=lambda v: abs(v - at)):
                if not any(o is not s and len(o.points) == 2 and abs(o.points[0][i] - to) < 0.3 * g and abs(o.points[1][i] - to) < 0.3 * g
                           and min(max(p[1 - i] for p in o.points), high) > max(min(p[1 - i] for p in o.points), low) for o in lines):
                    for j, e in [(k, 0), (k, 1), *((j, e) for _, _, j, e in beside)]:
                        p = list(points[j][e])
                        p[i] = to
                        points[j][e] = tuple(p)
                    break
        return [replace(s, points=points[k]) if k in points and points[k] != list(s.points) else s for k, s in enumerate(lines)]

    def _bars(self) -> None:
        """A line from grid point to grid point that a symbol's mark ends on between grid points is part of
        that symbol (a transistor's base bar, with collector and emitter slanting onto it): wiring is only
        ever met on the grid. So is a line running from one symbol stroke's end to another's with nothing
        else there, when those strokes are joined to each other: it closes an outline (an op-amp's upright
        side between its slanted ones), where a wire between two symbols closes none. Lines known to be
        wires by their colour stay wires."""
        eps = 0.05 * self.g
        changed = True
        while changed:
            changed = False
            tips = [p for s in self.art if not s.closed for p in (s.points[0], s.points[-1])]
            ends = [p for p in tips if not self.on_grid(p)]
            end_xy = np.array(ends, float).reshape(-1, 2)
            by_tip, by_dot = _Near(((p, 0) for p in tips), eps), _Near(((d, 0) for d in self.dots), eps)
            by_line = _Near(((p, j) for j, (c, e, _) in enumerate(self.cond) for p in (c, e)), eps)

            def ends_by(a, b):
                """The ends that may lie within eps of segment a-b: its box grown by eps (never stricter)."""
                t = eps * 1.001 + 1e-9
                hit = (min(a[0], b[0]) - t <= end_xy[:, 0]) & (end_xy[:, 0] <= max(a[0], b[0]) + t) \
                    & (min(a[1], b[1]) - t <= end_xy[:, 1]) & (end_xy[:, 1] <= max(a[1], b[1]) + t)
                return [ends[k] for k in np.flatnonzero(hit)]

            def closes(p, k):
                """p is a symbol stroke's end, and no other grid line or junction is there."""
                return bool(by_tip.near(p)) and not by_dot.near(p) and all(j == k for j in by_line.near(p))

            def joined(a, b):
                """Symbol strokes lead from a to b, touching one another."""
                r = 1.5 * math.dist(a, b) + 2 * self.g
                mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
                near = [s for s in self.art if box_dist(mid, s.box) < r]
                todo = [s for s in near if stroke_dist(a, s) < eps]
                seen = {id(s) for s in todo}
                while todo:
                    s = todo.pop()
                    if stroke_dist(b, s) < eps:
                        return True
                    for t in near:
                        if id(t) not in seen and any(stroke_dist(q, t) < eps for q in t_ends(s)) | \
                                any(stroke_dist(q, s) < eps for q in t_ends(t)):
                            seen.add(id(t))
                            todo.append(t)
                return False

            def t_ends(s):
                return (s.points[0], s.points[-1]) if not s.closed else tuple(s.points)

            for k, (a, b, sure) in enumerate(self.cond):
                if sure:
                    continue
                if closes(a, k) and closes(b, k) and joined(a, b) or \
                        any(seg_dist(p, a, b) < eps and min(math.dist(p, a), math.dist(p, b)) > eps for p in ends_by(a, b)):
                    self.art.append(Stroke([a, b]))
                    self.cond.pop(k)
                    changed = True
                    break

    def _pin_arrows(self) -> None:
        """A small filled arrow lying along a pin, its tip on the pin's end and on no symbol stroke (how OrCAD
        marks some pins), is no symbol of its own: it would take the pin as its own and cut the symbol off
        its wire."""
        g, eps = self.g, 0.05 * self.g
        rest = []
        for s in self.art:
            corners = list(dict.fromkeys((round(q[0], 3), round(q[1], 3)) for q in s.points))
            x0, y0, x1, y1 = s.box
            arrow = False
            if s.filled and s.closed and len(corners) == 3 and max(x1 - x0, y1 - y0) < 1.3 * g:
                for k, tip in enumerate(corners):
                    u, v = (q for j, q in enumerate(corners) if j != k)
                    base = ((u[0] + v[0]) / 2, (u[1] + v[1]) / 2)
                    # its tip touching a symbol stroke, it is that symbol's own arrow (a MOSFET's channel)
                    if any(t is not s and stroke_dist(tip, t) < eps for t in self.art):
                        continue
                    ahead = (2 * tip[0] - base[0], 2 * tip[1] - base[1])
                    if any(RAIL.match(t.text) and box_dist(ahead, t.box) < 0.8 * g for t in self.texts):
                        continue                               # a supply symbol, its name past the tip
                    behind = (2 * base[0] - tip[0], 2 * base[1] - tip[1])
                    if any(t.text[0] in "+-" and RAIL.match(t.text) and box_dist(behind, t.box) < 0.8 * g for t in self.texts):
                        continue                               # or behind it
                    if any(min(math.dist(tip, a), math.dist(tip, b)) < eps and seg_dist(base, a, b) < eps
                           for a, b, sure in self.cond if not sure):
                        arrow = True
                        break
            (self.out.graphics if arrow else rest).append(s)
        self.art = rest

    def _wires_off_the_grid(self, lines: list[Stroke], marks: list[Stroke], centres: list[P]) -> None:
        """Capacitors placed off the grid have their wires off it too. Follow them from the capacitors' pins, from
        line to line of the pins' width where two ends meet or a junction dot sits; a line that merely runs into
        the side of another ends there, on a symbol."""
        eps = 0.05 * self.g
        flat = [s for s in lines if len(s.points) == 2]
        widths = {round(s.width, 2) for s in flat for p in s.points if any(math.dist(p, q) < eps for q in self.pin_ends)}
        flat = [s for s in flat if round(s.width, 2) in widths]
        todo = [p for p in self.pin_ends if not self.on_grid(p)]
        if not todo:
            return
        ids = {id(s) for s in flat}                            # and from where the thinner line of a ground symbol begins
        others = [p for s in lines if id(s) not in ids and len(s.points) == 2 for p in s.points]
        todo += [p for s in flat for p in s.points if not self.on_grid(p) and any(math.dist(p, q) < eps for q in others)]
        seen: list[P] = []
        while todo:
            p = todo.pop()
            if any(math.dist(p, q) < eps for q in seen):
                continue
            seen.append(p)
            dotted = any(math.dist(p, c) < 2 * eps for c in centres)
            for s in flat:
                a, b = s.points
                if min(math.dist(p, a), math.dist(p, b)) < eps or dotted and seg_dist(p, a, b) < eps:
                    for q in (a, b):
                        meets = any(r is not s and min(math.dist(q, v) for v in r.points) < eps for r in lines) \
                            or any(math.dist(q, c) < 2 * eps for c in centres)
                        if meets and not any(box_dist(q, m.box) < eps and stroke_dist(q, m) < eps for m in marks if not m.filled):
                            todo.append(q)
        self.wired |= {(round(p[0], 2), round(p[1], 2)) for p in seen}

    def _entries_apart(self, slanted: list[Stroke], lines: list[Stroke]) -> list[Stroke]:
        """A bus entry printed in one stroke with its wire, cut from it where the wire begins."""
        widths = Counter(round(s.width, 2) for s in lines)
        usual = max(widths.most_common(1)[0][0], 0.05) if widths else 0.0
        thick = [s for s in lines if s.width > 2.2 * usual]
        trunk = SegIndex([q for s in thick for q in zip(s.points, s.points[1:])])
        reach = 0.1 + max((s.width for s in thick), default=0) / 2
        out = []
        for s in slanted:
            for turn in (False, True):
                if not thick or s.width > 2.2 * usual:
                    break
                own = [p for k, p in enumerate(s.points) if not k or math.dist(p, s.points[k - 1]) > 0.02]     # some print a point twice
                pts = own[::-1] if turn else own
                if len(pts) < 2:
                    break
                (ax, ay), (bx, by) = pts[:2]
                if 0.3 < min(abs(ax - bx), abs(ay - by)) and math.dist(*pts[:2]) < 6 \
                        and any(seg_dist(pts[0], *q) < reach for q in trunk.near(pts[0], reach)):
                    s = replace(s, points=pts)
                    if len(pts) == 2:
                        break
                    out.append(replace(s, points=pts[:2]))
                    s = replace(s, points=pts[1:])
            out.append(s)
        return out

    def _thick_groups(self, bold: list[Stroke]) -> list[list[Stroke]]:
        """Thick lines that go on into one another."""
        sets = _Sets(len(bold))
        for i, s in enumerate(bold):
            for j in range(i + 1, len(bold)):
                r = bold[j]
                near = 0.1 * self.g + max(s.width, r.width) / 2
                if box_gap(s.box, r.box) < near and (any(stroke_dist(p, r) < near for p in (s.points[0], s.points[-1])) or
                                                     any(stroke_dist(p, s) < near for p in (r.points[0], r.points[-1]))):
                    sets.join(i, j)
        return [[bold[i] for i in group] for group in sets.groups()]

    def _rails(self, bold: list[Stroke], lines: list[Stroke], centres: list[P]) -> set[int]:
        """The ids of the thick lines that are supply wires, drawn thick for their current, and no buses: no bus's
        name by them, no slanted entry on them, and what meets them does so end to end or at a junction dot."""
        g, rails = self.g, set()
        if not bold:
            return rails
        thick = {id(s) for s in bold}
        thin = [s for s in lines if id(s) not in thick and len(s.points) > 1]
        for trunk in self._thick_groups(bold):
            reach = 0.1 * g + max(s.width for s in trunk) / 2
            box = bounds(trunk)
            on = [(p, s) for s in thin if box_gap(s.box, box) < reach for p in (s.points[0], s.points[-1])
                  if any(stroke_dist(p, b) < reach for b in trunk)]
            dots = [d for d in centres if box_dist(d, box) < reach and any(stroke_dist(d, b) < reach for b in trunk)]
            ends = [p for s in trunk for p in (s.points[0], s.points[-1])]
            if not all(straight(s) for s in trunk) or any(
                    not straight(s) and self.wire_color in (None, s.color) and len(s.points) == 2 for _, s in on):
                continue
            if any(bus_name(t.text) and min(box_gap(t.box, s.box) for s in trunk) < 1.5 * g for t in self.texts):
                continue
            met = {self.snap(q) for q in ends for p, _ in on if math.dist(p, q) < reach}
            if (dots or len(met) > 1 or on and self.wire_color is not None) and all(any(math.dist(p, q) < 2 * reach for q in dots + ends) for p, _ in on):
                rails |= {id(s) for s in trunk}
        return rails

    def _draw_buses(self, bold: list[Stroke], slim: list[Stroke], lines: list[Stroke], least: int):
        """Make buses of the thick lines that carry a bus's name (DATA[0:31]) or have `least` entries: short
        slanted lines from them to a wire's end. Returns the strokes that are left, and the ids of those taken."""
        g, taken = self.g, set()
        tips = [p for s in lines if not any(s is b for b in bold) for p in (s.points[0], s.points[-1])]
        for trunk in self._thick_groups(bold):
            if max(max(s.box[2] - s.box[0], s.box[3] - s.box[1]) for s in trunk) < 3 * g:
                continue                                       # a symbol's thick marks
            x0, y0, x1, y1 = bounds(trunk)
            corners = Counter(self.snap(p) for s in trunk for p in (s.points[0], s.points[-1]))
            if min(x1 - x0, y1 - y0) > g and all(straight(s) for s in trunk) and len(corners) == 4 \
                    and set(corners) == {self.snap(p) for p in ((x0, y0), (x1, y0), (x0, y1), (x1, y1))}:
                self.thick_boxes.append(Stroke([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], trunk[0].width, trunk[0].color))
                taken |= {id(s) for s in trunk}                # a part's box in thick lines
                continue
            reach = 0.1 * g + max(s.width for s in trunk) / 2
            entries = []
            for s in slim:
                for p, q in (s.points, s.points[::-1]):
                    if any(box_dist(p, b.box) < reach and stroke_dist(p, b) < reach for b in trunk) \
                            and any(math.dist(q, v) < 0.15 * g for v in tips):
                        entries.append((s, self.snap(p), self.snap(q)))
                        break
            named = []
            for i, t in enumerate(self.texts):
                name = bus_name(t.text) if i not in self.used else None
                if name:
                    far, b = min((box_gap(t.box, bounds([Stroke([a, c])])), (a, c)) for s in trunk for a, c in zip(s.points, s.points[1:]))
                    if far < 1.5 * g:
                        named.append((i, name, b))
            if not named and len(entries) < least:
                continue
            drawn = [(self.snap(a), self.snap(b)) for s in trunk for a, b in zip(s.points, s.points[1:])]
            drawn = [(a, b) for a, b in drawn if a != b]
            self.out.buses += drawn
            taken |= {id(s) for s in trunk}
            for s, p, q in entries:
                if min(abs(p[0] - q[0]), abs(p[1] - q[1])) > 0.5 * g and any(seg_dist(p, *w) < 0.05 * g for w in drawn):
                    self.out.bus_entries.append((p, q))
                    taken.add(id(s))
            named.sort(key=lambda n: -_bus_size(n[1]))         # KiCad takes one name: the widest; the others stay as text
            for i, name, (a, b) in named[:1]:
                self.used.add(i)
                c = self.texts[i].center
                a, b = self.snap(a), self.snap(b)
                n = max(1, round(math.dist(a, b) / g))
                at = min((self.snap((a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n)) for k in range(n + 1)),
                         key=lambda v: math.dist(v, c))
                self.out.bus_names.append((name, at if any(seg_dist(at, *w) < 0.05 * g for w in drawn) else a, self.texts[i]))
        return [s for s in bold + slim if id(s) not in taken], taken

    def _hairline_plates(self, lines: list[Stroke]) -> tuple[list[Stroke], list[Stroke]]:
        """Capacitor plates drawn on the grid, which nothing but their width tells from wires: two equal parallel
        lines, much thinner than the line that comes to the middle of each from outside. Side by side the plates of
        a row of capacitors touch, so each is kept short (self.plates has the whole ones) until parts are made out."""
        g, eps = self.g, 0.1 * self.g
        flat = [s for s in lines if len(s.points) == 2]
        ends = defaultdict(list)
        for s in flat:
            for p, q in (s.points, s.points[::-1]):
                ends[self.snap(p)].append((p, q, s))

        def middle(s):
            return (s.points[0][0] + s.points[1][0]) / 2, (s.points[0][1] + s.points[1][1]) / 2

        def led(s, m, way):
            """The thicker lines that come to m, the middle of s, from the side opposite to `way`."""
            return [(p, q, t) for p, q, t in ends.get(self.snap(m), ())
                    if math.dist(p, q) > eps and math.dist(p, m) < eps and s.width < 0.5 * t.width and
                    (q[0] - p[0]) * way[0] + (q[1] - p[1]) * way[1] < -0.95 * math.dist(p, q) * math.hypot(*way)]

        short = [(s, middle(s)) for s in flat if 0.8 * g < math.dist(*s.points) < 4.5 * g]
        plates: dict[int, Stroke] = {}
        pins = {}
        for i, (s, m) in enumerate(short):
            (ax, ay), (bx, by) = s.points
            length = math.dist(*s.points)
            for r, n in short[i + 1:]:
                gap = math.dist(m, n)
                way = n[0] - m[0], n[1] - m[1]
                if 0.1 * g < gap < min(2.2 * g, 0.6 * length) and abs(math.dist(*r.points) - length) < eps \
                        and abs(way[0] * (bx - ax) + way[1] * (by - ay)) < 0.05 * gap * length \
                        and abs((r.points[1][0] - r.points[0][0]) * way[0] + (r.points[1][1] - r.points[0][1]) * way[1]) < 0.05 * gap * length \
                        and (one := led(s, m, way)) and (two := led(r, n, (-way[0], -way[1]))):
                    plates[id(s)], plates[id(r)] = (s, r), (r, s)
                    pins.update((id(t), (p, q)) for p, q, t in one + two)
        cut = {}
        for s, _ in plates.values():
            m, k = middle(s), 0.7
            cut[id(s)] = Stroke([(m[0] + (p[0] - m[0]) * k, m[1] + (p[1] - m[1]) * k) for p in s.points], s.width, s.color)
        for s, r in plates.values():
            self.plates[id(cut[id(s)])] = s
            self.mates[id(cut[id(s)])] = id(cut[id(r)])
        out = []
        for s in lines:
            if id(s) in pins:                                  # where the wire laid over the pin begins, the pin ends
                p, q = pins[id(s)]
                over = [c for o in flat if o is not s for c, d in (o.points, o.points[::-1])
                        if seg_dist(c, p, q) < eps and min(math.dist(c, p), math.dist(c, q)) > eps
                        and seg_dist(q, c, d) < eps]
                if over:
                    s = Stroke([p, min(over, key=lambda c: math.dist(c, p))], s.width, s.color)
                self.pin_ends.append(s.points[1] if over else q)
            if id(s) not in plates:
                out.append(s)
        return out, list(cut.values())

    def _plates_before_arcs(self, lines: list[Stroke], art: list[Stroke]) -> dict[int, Stroke]:
        """The straight plates of capacitors whose other plate is an arc, when they lie on the grid as wires do: a
        line comes to the middle from outside, none to the ends, and an arc as long (whole or in halves) bulges
        towards it from the other side."""
        g, eps = self.g, 0.1 * self.g
        arcs = [s for s in art if len(s.points) > 4 and not s.closed and not s.filled
                or len(s.points) > 8 and s.closed and s.filled]             # or a sickle, a thick arc's outline
        flat = [s for s in lines if len(s.points) == 2]
        found = {}
        for s in flat if arcs else ():
            a, b = s.points
            length = math.dist(a, b)
            if not 0.8 * g < length < 5 * g:
                continue
            m = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
            u = (b[0] - a[0]) / length, (b[1] - a[1]) / length
            others = [(p, q) for o in flat if o is not s for p, q in (o.points, o.points[::-1])]
            if any(min(math.dist(p, a), math.dist(p, b)) < eps for p, _ in others):
                continue
            for way in (1, -1):
                n = -u[1] * way, u[0] * way
                if not any(math.dist(p, m) < eps and (q[0] - p[0]) * n[0] + (q[1] - p[1]) * n[1] < -0.95 * math.dist(p, q) < 0
                           for p, q in others):
                    continue
                pts = []                                       # (along the plate from its middle, away from it)
                for o in arcs:
                    own = [((p[0] - m[0]) * u[0] + (p[1] - m[1]) * u[1], (p[0] - m[0]) * n[0] + (p[1] - m[1]) * n[1]) for p in o.points]
                    if all(abs(x) < 0.6 * length and eps < y < min(2.2 * g, 0.7 * length) for x, y in own):
                        pts += own
                if pts and min(x for x, _ in pts) < -0.4 * length and max(x for x, _ in pts) > 0.4 * length:
                    near, left, right = min(pts, key=lambda p: p[1]), min(pts), max(pts)
                    if abs(near[0]) < 0.15 * length and min(left[1], right[1]) > near[1] + 0.05 * length:
                        found[id(s)] = s
        return found

    def _pentagons(self) -> None:
        """A port's outline drawn line by line, two slanted lines from its tip and three straight ones back
        round, becomes one closed outline: its straight lines, on the grid, would read as wires."""
        g, eps = self.g, 0.15 * self.g
        flat = [((a, b), ("c", k)) for k, (a, b, sure) in enumerate(self.cond) if not sure and math.dist(a, b) < 12 * g]
        slant, dots = [], list(self.dots)
        for k, s in enumerate(self.art):
            if len(s.points) != 2 or s.closed:
                continue
            (ax, ay), (bx, by) = s.points
            if min(abs(ax - bx), abs(ay - by)) < 0.1 * g:
                flat.append(((s.points[0], s.points[1]), ("a", k)))
            elif math.dist(*s.points) < 4 * g:
                slant.append((s.points, k))
        gone, made = set(), []

        def back(p, way):
            """The short straight lines from p that lead away from the tip: [(other end, key)]."""
            out = []
            for (o, q), key in flat:
                for u, v in ((o, q), (q, o)):
                    n = math.dist(u, v)
                    if math.dist(u, p) < eps and n > eps and \
                            (v[0] - u[0]) * way[0] + (v[1] - u[1]) * way[1] > 0.98 * n * math.hypot(*way):
                        out.append((v, key))
            return out

        def closing(p, q):
            """The lines from p to q: one, or two that meet on the way, where a wire comes to the port's back."""
            n = math.dist(p, q)
            on = [(u, v, key) for (u, v), key in flat if math.dist(u, v) < n + eps and seg_dist(u, p, q) < eps and seg_dist(v, p, q) < eps]
            whole = [[key] for u, v, key in on if math.dist(u, v) > n - eps]
            return whole or [[one, two] for i, (a, b, one) in enumerate(on) for c, d, two in on[i + 1:]
                             if abs(math.dist(a, b) + math.dist(c, d) - n) < eps
                             and min(math.dist(v, p) for v in (a, b, c, d)) < eps > min(math.dist(v, q) for v in (a, b, c, d))]

        for i, (s, k) in enumerate(slant):
            for r, j in slant[i + 1:]:
                if ("a", k) in gone or ("a", j) in gone:
                    continue
                pair = next(((tip, a, b) for tip, a in (s, s[::-1]) for u, b in (r, r[::-1])
                             if math.dist(tip, u) < eps), None)
                if pair is None:
                    continue
                tip, a, b = pair
                if abs(math.dist(a, tip) - math.dist(b, tip)) > eps:
                    continue
                # ports stacked against one another share a side: a line may serve two of them
                way = (a[0] + b[0]) / 2 - tip[0], (a[1] + b[1]) / 2 - tip[1]
                found = [(one, two, keys) for one in back(a, way) for two in back(b, way) if one[1] != two[1]
                         for keys in closing(one[0], two[0])]
                if not found:
                    continue
                one, two, end = min(found, key=lambda v: math.dist(a, v[0][0]))
                if any(math.dist(d, q) < eps for d in dots for q in (a, b, one[0], two[0])):
                    continue
                gone |= {("a", k), ("a", j), one[1], two[1], *end}
                made.append(Stroke([tip, a, one[0], two[0], b, tip]))
        # stacked ports print the side they share twice: the second copy is no wire
        sides = [side for s in made for side in zip(s.points, s.points[1:])]
        gone |= {key for (a, b), key in flat if any(seg_dist(a, *v) < eps and seg_dist(b, *v) < eps for v in sides)}
        self.cond = [v for k, v in enumerate(self.cond) if ("c", k) not in gone]
        self.art = [v for k, v in enumerate(self.art) if ("a", k) not in gone] + made

    def _outlines(self) -> None:
        """Boxes drawn as four separate lines become one closed outline."""
        g = self.g
        spots: dict[tuple, list] = defaultdict(list)

        def key(p):
            """The corner p is at: ends moved onto the grid lie a little off those that were not."""
            x, y = math.floor(p[0] / g * 5), math.floor(p[1] / g * 5)
            near = [q for i in (x - 1, x, x + 1) for j in (y - 1, y, y + 1) for q in spots[i, j] if math.dist(p, q) < 0.15 * g]
            if near:
                return min(near, key=lambda q: math.dist(p, q))
            spots[x, y].append(p)
            return p

        lines = [(a, b, ("c", k)) for k, (a, b, sure) in enumerate(self.cond) if not sure]
        lines += [(s.points[0], s.points[1], ("a", k)) for k, s in enumerate(self.art)
                  if len(s.points) == 2 and straight(s)]
        # a side that only starts on the grid
        lines += [(a, b, ("l", k)) for k, (a, b) in enumerate(self.leads) if straight(Stroke([a, b]))]
        at = defaultdict(list)
        for a, b, k in lines:
            if math.dist(a, b) > 1.5 * (self.step or g):
                at[key(a)].append((b, k))
                at[key(b)].append((a, k))
        dots = {key(p) for p in self.dots}
        gone, boxes = set(), []
        for a, b, k in lines:
            if k in gone or abs(a[1] - b[1]) > 0.02 or math.dist(a, b) <= 1.5 * (self.step or g):
                continue
            for c, k2 in at[key(a)]:
                for d, k3 in at[key(b)]:
                    if max(abs(c[0] - a[0]), abs(d[0] - b[0]), abs(c[1] - d[1])) > 0.1 * g or k2 in gone or k3 in gone:
                        continue
                    k4 = next((q for e, q in at[key(c)] if key(e) == key(d) and q not in gone), None)
                    corners = [key(v) for v in (a, b, c, d)]
                    if k4 is None or any(len(at[v]) != 2 or v in dots for v in corners):
                        continue
                    box = bounds([Stroke([a, b, d, c])])
                    if self.wire_color is None and sum(box_in(t.box, box) for t in self.texts) < 2 \
                            and sum(1 for t in self.texts if NUMBER.fullmatch(t.text) and self._edge_distance(t, box) < 3 * g) < 4:
                        continue                               # could as well be a loop of wire
                    gone |= {k, k2, k3, k4}
                    boxes.append(Stroke([a, b, d, c, a]))
                    break
                if k in gone:
                    break
        self.cond = [v for k, v in enumerate(self.cond) if ("c", k) not in gone]
        self.art = [v for k, v in enumerate(self.art) if ("a", k) not in gone] + boxes
        self.leads = [v for k, v in enumerate(self.leads) if ("l", k) not in gone]
        rest = []
        for s in self.art:                                     # a box with wiring inside is drawn round parts, not one
            b = s.box
            if is_rect(s) and self._sheet(s):
                self.out.graphics.append(s)                    # the sheet's frame
                continue
            if is_rect(s) and min(b[2] - b[0], b[3] - b[1]) > 8 * g and \
                    sum(re.fullmatch(r"[RCLD]\d+", t.text) is not None and box_in(t.box, b) and self._edge_distance(t, b) > 3 * g
                        for t in self.texts) > 1 and \
                    not any(re.fullmatch(r"\d{1,3}", t.text) and self._edge_distance(t, b) < 2 * g for t in self.texts):
                self.out.graphics.append(s)
                continue
            if is_rect(s) and min(b[2] - b[0], b[3] - b[1]) > 4 * g and \
                    sum(inside(a, b, -0.1 * g) and inside(c, b, -0.1 * g) for a, c, _ in self.cond) > 3 and \
                    not (any(REF.fullmatch(t.text) and re.match(r"[A-Z]+", t.text).group() in PREFIXES and
                             self._edge_distance(t, b) < 3 * g for t in self.texts)
                         and sum(1 for t in self.texts if NUMBER.fullmatch(t.text) and self._edge_distance(t, b) < 3 * g) >= 2):
                self.out.graphics.append(s)
            else:
                rest.append(s)
        self.art = rest

    @staticmethod
    def _edge_distance(t: Text, box) -> float:
        """Distance from a text's centre to a box edge, or to the box when outside it."""
        x0, y0, x1, y1 = box
        x, y = t.center
        if x0 <= x <= x1 and y0 <= y <= y1:
            return min(x - x0, x1 - x, y - y0, y1 - y)
        return box_gap(t.box, box)

    def _is_part(self, box) -> bool:
        """Whether a designator and pin numbers stand along an outline."""
        near = [t for t in self.texts if self._edge_distance(t, box) < 3 * self.g]
        return any(REF.fullmatch(t.text) and re.match(r"[A-Z]+", t.text).group() in PREFIXES for t in near) \
            and sum(bool(re.fullmatch(r"\d{1,3}", t.text)) for t in near) >= 4

    def _dashes(self) -> None:
        """Dashed lines are drawn around things; they are no part of a symbol."""
        g = self.g
        rows = defaultdict(list)
        for s in self.art:
            if len(s.points) == 2 and straight(s) and 0.02 < math.dist(*s.points) < 5 * g:
                x0, y0, x1, y1 = s.box
                flat = y1 - y0 < 0.02
                rows[flat, round(y0 if flat else x0, 1), s.color].append((x0 if flat else y0, x1 if flat else y1, s))
        for k, (a, b, sure) in enumerate(self.cond):
            if not sure and math.dist(a, b) < 5 * g:
                flat = abs(a[1] - b[1]) < 0.02
                lo, hi = sorted((a[0], b[0]) if flat else (a[1], b[1]))
                rows[flat, round(a[1] if flat else a[0], 1), None].append((lo, hi, k))
        gone = set()
        for row in rows.values():
            row.sort(key=lambda r: r[:2])
            run = [row[0]]
            for item in row[1:] + [(1e9, 1e9, None)]:
                if 0.1 * g < item[0] - run[-1][1] < 2 * g and abs((item[1] - item[0]) - (run[0][1] - run[0][0])) < 0.2 * g:
                    run.append(item)
                    continue
                if len(run) > 6:
                    gone |= {r[2] if isinstance(r[2], int) else id(r[2]) for r in run}
                run = [item]
        self.out.graphics += [s for s in self.art if id(s) in gone]
        self.out.graphics += [Stroke([a, b]) for k, (a, b, _) in enumerate(self.cond) if k in gone]
        self.art = [s for s in self.art if id(s) not in gone]
        self.cond = [c for k, c in enumerate(self.cond) if k not in gone]

    def overbars(self) -> None:
        """A bar drawn along the top of a text marks it active low: ~{NAME} in KiCad."""
        g = self.g
        bars = [(a, b, ("c", k)) for k, (a, b, sure) in enumerate(self.cond) if not sure]
        bars += [(s.points[0], s.points[1], ("a", k)) for k, s in enumerate(self.art) if len(s.points) == 2 and straight(s)]
        bars += [(a, b, ("l", k)) for k, (a, b) in enumerate(self.leads)]
        bars = [(p, q, (key,)) if (p[0], p[1]) <= (q[0], q[1]) else (q, p, (key,)) for p, q, key in bars]
        bars.sort(key=lambda b: (round(b[0][1], 1), b[0][0]) if abs(b[0][1] - b[1][1]) < 0.02 else (-round(b[0][0], 1), b[0][1]))
        runs: list[tuple] = []
        for p, q, key in bars:                                 # drawn letter by letter by some programs
            if runs and math.dist(runs[-1][1], p) < 0.06 * g and (abs(runs[-1][0][1] - q[1]) < 0.02
                                                                  or abs(runs[-1][0][0] - q[0]) < 0.02):
                runs[-1] = (runs[-1][0], q, runs[-1][2] + key)
            else:
                runs.append((p, q, key))
        bars = bars + [r for r in runs if len(r[2]) > 1]
        gone = set()
        for t in self.texts:
            if len(t.text) < 2 or "~{" in t.text:
                continue
            a = math.radians(t.angle)
            dx, dy = math.cos(a), -math.sin(a)                 # along the text as it is read
            ux, uy = -math.sin(a), -math.cos(a)                # up, as the text is read
            over: set[int] = set()
            keys: list = []
            for p, q, key in bars:
                if any(k in gone for k in key):
                    continue
                up = [(v[0] - t.x) * ux + (v[1] - t.y) * uy for v in (p, q)]
                if not all(0.6 * t.size < u < 1.2 * t.size for u in up):
                    continue
                s0, s1 = sorted((v[0] - t.x) * dx + (v[1] - t.y) * dy for v in (p, q))
                # a bar over the whole text or over some of its letters (Altium: "H\O\L\D\(D3)")
                if s0 < -0.15 * g or s1 > t.length + 0.3 * g or s1 - s0 < 0.3 * t.size:
                    continue
                if self._joined(p, q, key) or self._rung(p, q, key):
                    continue                                   # a wire above the text, or a ground symbol's bar
                span = t.span(s0 - 0.1 * t.size, s1 + 0.1 * t.size)
                if span and span != (0, len(t.text)) and t.stops and len(t.stops) == len(t.text) + 1 and \
                        max(abs(s0 - t.stops[span[0]]), abs(s1 - t.stops[span[1]])) > 0.3 * t.size:
                    continue                                   # over some letters, but not from one to another
                if span:
                    over.update(range(*span))
                    keys.append(key)
            if not over:
                continue
            for key in keys:
                gone.update(key)
            text = ""
            for k, ch in enumerate(t.text):
                if k in over and k - 1 not in over:
                    text += "~{"
                text += ch
                if k in over and k + 1 not in over:
                    text += "}"
            t.text = text
        self.cond = [v for k, v in enumerate(self.cond) if ("c", k) not in gone]
        self.art = [v for k, v in enumerate(self.art) if ("a", k) not in gone]
        self.leads = [v for k, v in enumerate(self.leads) if ("l", k) not in gone]

    def _joined(self, p: P, q: P, key: tuple) -> bool:
        """Whether anything but the strokes in `key` meets the bar p-q: a stroke ending on it (the stem of
        a supply symbol, a wire), a stroke crossing it, or a junction dot."""
        eps = 0.05 * self.g
        others = [(a, b) for k, (a, b, _) in enumerate(self.cond) if ("c", k) not in key]
        others += [(a, b) for k, (a, b) in enumerate(self.leads) if ("l", k) not in key]
        others += [(s.points[0], s.points[-1]) for k, s in enumerate(self.art) if ("a", k) not in key]
        box = bounds([Stroke([p, q])])
        if any(seg_dist(d, p, q) < eps for d in self.dots):
            return True
        for a, b in others:
            if box_gap(bounds([Stroke([a, b])]), box) > eps:
                continue
            if seg_dist(a, p, q) < eps or seg_dist(b, p, q) < eps or seg_dist(p, a, b) < eps or seg_dist(q, a, b) < eps:
                return True
        return False

    def _rung(self, p: P, q: P, key: tuple) -> bool:
        """Whether p-q is one of a ladder of parallel bars of other lengths centred on one line: a ground symbol."""
        g = self.g
        flat = abs(p[1] - q[1]) < 0.02
        mid = ((p[0] + q[0]) / 2, (p[1] + q[1]) / 2)
        length = math.dist(p, q)
        others = [(a, b) for k, (a, b, _) in enumerate(self.cond) if ("c", k) not in key]
        others += [(s.points[0], s.points[1]) for k, s in enumerate(self.art)
                   if ("a", k) not in key and len(s.points) == 2 and straight(s)]
        for a, b in others:
            if (abs(a[1] - b[1]) < 0.02) != flat or abs(math.dist(a, b) - length) < 0.1 * g:
                continue
            m = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            along, away = (m[0] - mid[0], m[1] - mid[1]) if flat else (m[1] - mid[1], m[0] - mid[0])
            if abs(along) < 0.1 * g and 0.1 * g < abs(away) < 0.9 * g:
                return True
        return False

    def crosses(self) -> None:
        """Two slanted strokes crossing on a pin's end, touching nothing else: left unconnected on purpose."""
        g = self.g
        slant = [s for s in self.art if len(s.points) == 2 and not straight(s) and math.dist(*s.points) < 3 * g]
        ends = {p for a, b, _ in self.cond for p in (a, b)}
        gone: set[int] = set()
        for i, s in enumerate(slant):
            x0, y0, x1, y1 = s.box
            c = self.snap(((x0 + x1) / 2, (y0 + y1) / 2))
            if id(s) in gone or c not in ends or math.dist(c, ((x0 + x1) / 2, (y0 + y1) / 2)) > 0.12 * g:
                continue
            for t in slant[i + 1:]:
                if max(abs(a - b) for a, b in zip(s.box, t.box)) < 0.05 * g:
                    if not any(o is not s and o is not t and any(stroke_dist(p, o) < 0.1 * g for p in s.points + t.points)
                               for o in self.art):
                        gone |= {id(s), id(t)}
                        self.out.no_connects.append(c)
                    break
        self.art = [s for s in self.art if id(s) not in gone]

    def grounds(self) -> None:
        """Ground symbols drawn as a ladder of shortening bars, taken out before neighbours overlap them."""
        g = self.g
        self.ladders: list[Part] = []
        bars = [(s.points[0], s.points[1], s) for s in self.art if len(s.points) == 2 and straight(s)]
        # off the grid, a bar may have one end on it by chance and be taken for a lead
        by_chance = {}
        for lead in self.leads if self.pin_ends else ():
            s = Stroke(list(lead))
            if straight(s):
                bars.append((*lead, s))
                by_chance[id(s)] = lead
        ends = Counter(p for a, b, _ in self.cond for p in (a, b))
        loose = {}                                             # as may a whole bar lie on it, touching nothing
        for k, (a, b, sure) in enumerate(self.cond):
            if not sure and ends[a] == ends[b] == 1 and math.dist(a, b) < 4 * g:
                s = Stroke([a, b])
                bars.append((a, b, s))
                loose[id(s)] = k
        used: set[int] = set()
        drop = set()
        tops = [(a, b, k) for k, (a, b, sure) in enumerate(self.cond) if not sure]
        tops += [(a, b, -1 - k) for k, (a, b, _) in enumerate(bars)]
        for a, b, k in tops:
            length = math.dist(a, b)
            mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            at = self.snap(mid)
            # a symbol off the grid hangs on its own short line, which starts at the end of a wire
            stem = next(((o, i) for o, i in self.leads if self.pin_ends and math.dist(i, mid) < 0.1 * g
                         and (round(o[0], 4), round(o[1], 4)) == self.snap(o)), None)
            if not 1.2 * g < length < 5 * g or not stem and (math.dist(mid, at) > 0.12 * g or not ends[at]):
                continue
            flat = abs(a[1] - b[1]) < 0.02
            rungs = {1: [], -1: []}
            long = {1: [], -1: []}                             # bars as long as the top, further along
            for c, d, s in bars:
                if id(s) in used or (abs(c[1] - d[1]) < 0.02) != flat:
                    continue
                m = ((c[0] + d[0]) / 2, (c[1] + d[1]) / 2)
                off, away = (m[0] - mid[0], m[1] - mid[1]) if flat else (m[1] - mid[1], m[0] - mid[0])
                if abs(off) < 0.1 * g and 0.1 * g < abs(away) < 4 * g:
                    side_of = 1 if away > 0 else -1
                    if math.dist(c, d) > 0.9 * length:
                        long[side_of].append(abs(away))
                    elif abs(away) < 2.2 * g:
                        rungs[side_of].append((abs(away), math.dist(c, d), s))
            key = max(rungs, key=lambda k_: len(rungs[k_]))
            side = rungs[key]
            side.sort(key=lambda r: r[0])
            if not side or any(x[1] <= y[1] for x, y in zip(side, side[1:])):
                continue
            # a long plate again past a short one: a battery's cells (long, short, long, short), no ground
            if any(a_ > side[0][0] for a_ in long[key]):
                continue
            art = [Stroke([a, b])] + [r[2] for r in side]
            used |= {id(s) for s in art}
            drop |= {loose[id(s)] for s in art if id(s) in loose}
            if k >= 0:
                drop.add(k)
            else:
                used.add(id(bars[-1 - k][2]))
            if stem:
                self.leads.remove(stem)
                self.ladders.append(Part([*art, Stroke(list(stem))], [Pin(stem[0], stem[0])]))
            else:
                self.ladders.append(Part(art, [Pin(at, at)]))
        self.cond = [c for k, c in enumerate(self.cond) if k not in drop]
        self.art = [s for s in self.art if id(s) not in used]
        self.leads = [v for v in self.leads if not any(v is lead and i in used for i, lead in by_chance.items())]

    def _apart(self, p: P, q: P) -> bool:
        """Whether the marks at p and at q belong to different symbols."""
        eps = 0.1 * self.g
        at_p, at_q = ([s for s in self.art if box_dist(v, s.box) < eps and stroke_dist(v, s) < eps] for v in (p, q))
        return bool(at_p and at_q) and box_gap(bounds(at_p), bounds(at_q)) > 1.1 * self.g

    def pins_by_colour(self) -> None:
        """When wires have a colour of their own, the other strokes are symbols: the ones whose
        outer end is free and meets a wire, another pin or a pin number are pins."""
        self.pins: list[tuple[P, P]] = []                      # (outer end, end at the body)
        if self.wire_color is None:
            return
        eps = 0.1 * self.g
        own = [(a, b) for a, b, sure in self.cond if not sure] + self.leads
        wires = [(a, b) for a, b, sure in self.cond if sure]

        def through(a, b):
            """a-b runs through symbol art: the middle of a diode's line, not a piece of its pin."""
            def side(p, q, r):
                return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
            return any(side(a, b, c) * side(a, b, d) < 0 and side(c, d, a) * side(c, d, b) < 0
                       for st in self.art if box_gap(st.box, bounds([Stroke([a, b])])) < eps
                       for c, d in zip(st.points, st.points[1:])
                       if min(seg_dist(a, c, d), seg_dist(b, c, d)) > eps)     # a lead just ends on a plate

        # with a pin's end at both its ends: a pin that enters a round envelope (a valve's) crosses art as well
        tips = Counter(self.snap(p) for piece in own for p in piece)
        body = {(a, b) for a, b in own if tips[self.snap(a)] > 1 and tips[self.snap(b)] > 1 and through(a, b)}
        touched: dict[P, bool] = {}

        def on_art(p):
            if p not in touched:
                touched[p] = any(box_dist(p, s.box) < eps and stroke_dist(p, s) < eps for s in self.art)
            return touched[p]

        # Plotters can split a pin into several collinear strokes before its body.
        pieces, wiring = SegIndex(own), SegIndex(wires)

        def cell(p):
            return math.floor(p[0] / self.g), math.floor(p[1] / self.g)

        ends = defaultdict(set)
        for k, piece in enumerate(own):
            for p in piece:
                ends[cell(p)].add(k)

        def partner(i):
            """(j, far end of i, far end of j) of a piece that goes straight on from piece i."""
            a, b = own[i]
            for p, q in ((a, b), (b, a)):
                x, y = cell(p)
                for j in sorted({j for dx in (-1, 0, 1) for dy in (-1, 0, 1) for j in ends.get((x + dx, y + dy), ())}):
                    if j == i or own[j] is None or own[j] in body:
                        continue
                    c, d = own[j]
                    v = d if math.dist(p, c) < eps else c if math.dist(p, d) < eps else None
                    if v is None or seg_dist(p, q, v) > eps or on_art(p) or on_art(q) and on_art(v) and self._apart(q, v):
                        continue
                    if sum(seg_dist(p, *s) < eps for s in pieces.near(p, eps)) > 2 or \
                            any(seg_dist(p, *w) < eps for w in wiring.near(p, eps)):
                        continue                               # something else joins there
                    return j, q, v
            return None

        for i in range(len(own)):
            while own[i] is not None and own[i] not in body and (found := partner(i)):
                j, q, v = found
                own[i], own[j] = (q, v), None
                ends[cell(q)].add(i)
                ends[cell(v)].add(i)
        own = [o for o in own if o is not None]
        met = set(self.out.no_connects) | self.dots | {p.pins[0].at for p in self.ladders}
        for k, (a, b) in enumerate(own):
            for inner, outer in ((a, b), (b, a)):
                if not any(stroke_dist(inner, s) < eps for s in self.art):
                    continue
                contacts = [p for w in wires for p in w if seg_dist(p, inner, outer) < eps
                            and eps < math.dist(p, inner) < math.dist(inner, outer) - eps]
                if contacts:
                    own[k] = (inner, min(contacts, key=lambda p: math.dist(p, inner)))
                    break

        def on(p, s):
            """p rests on the stroke s: a lead may stop at a thick bar's edge, not its middle line."""
            return stroke_dist(p, s) < eps + s.width / 2

        def free(p, k):
            return not any(j != k and seg_dist(p, *o) < eps for j, o in enumerate(own)) \
                and not any(on(p, s) for s in self.art)

        def alone(mark, k):
            return not any(j != k and (on(v, mark) or on(w, mark)) for j, (v, w) in enumerate(own)) \
                and not any(s is not mark and any(on(p, mark) for p in s.points) for s in self.art)

        # outlines of symbols; one with wires or junctions inside is a frame drawn round a group of parts
        outlines = [s.box for s in self.art if s.closed and is_rect(s)
                    and not any(inside(d, s.box, -0.1 * self.g) for d in self.dots)
                    and not any(inside(a, s.box, -0.1 * self.g) and inside(b, s.box, -0.1 * self.g) for a, b in wires)]
        marks = []
        for k, (a, b) in enumerate(own):
            chosen = None
            for outer, inner in ((a, b), (b, a)) if (a, b) not in body else ():
                if not self.on_grid(outer):
                    continue
                joined = self.snap(outer) in met or any(seg_dist(outer, *w) < eps for w in wires)
                numbered = self._number_by(a, b)
                # pins of several parts may meet on a junction dot; nothing but wiring has one
                dotted = self.snap(outer) in self.dots and not any(on(outer, s) for s in self.art)
                if (free(outer, k) or dotted) and (joined or numbered):
                    chosen = (self.snap(outer), inner)
                elif not free(inner, k):
                    # its outer end sits on another pin, or on a ground symbol's arrowhead
                    there = [s for s in self.art if on(outer, s)]
                    mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
                    beyond = [w if math.dist(v, outer) < eps else v for j, (v, w) in enumerate(own)
                              if j != k and min(math.dist(v, outer), math.dist(w, outer)) < eps]
                    stubs = [s for s in there if len(s.points) == 2 and straight(s) and
                             abs((s.points[1][0] - s.points[0][0]) * (b[1] - a[1]) - (s.points[1][1] - s.points[0][1]) * (b[0] - a[0])) < 1e-3]
                    tips = [max(s.points, key=lambda p: math.dist(p, outer)) for s in there]
                    chevron = len(there) == 2 and all(len(s.points) == 2 for s in there) and \
                        all(eps < math.dist(p, outer) < 2 * self.g and
                            (p[0] - outer[0]) * (inner[0] - outer[0]) +
                            (p[1] - outer[1]) * (inner[1] - outer[1]) < 0 for p in tips) and \
                        abs(math.dist(tips[0], outer) - math.dist(tips[1], outer)) < eps
                    if chevron:
                        chosen = (self.snap(outer), inner)
                        break
                    if stubs and len(stubs) == len(there) == 1:
                        tip = max(stubs[0].points, key=lambda v: math.dist(v, outer))
                        beyond, there = [tip], []
                    if not there and len(beyond) == 1:         # two symbols joined pin to pin
                        if numbered or self._apart(inner, beyond[0]):
                            chosen = (self.snap(outer), inner)
                    elif (numbered and not there) or (len(there) == 1 and not inside(mid, there[0].box)
                                                      and alone(there[0], k) and self._points_away(
                            Part(there, [Pin(self.snap(outer), self.snap(outer))]))):
                        chosen = (self.snap(outer), inner)
                if chosen:
                    break
            # a pin sticks out of its outline: a line whose free end lies within a drawn outline is part of
            # the drawing inside it (the lines between the diodes of a TVS array), whatever number is near
            if chosen and any(inside(chosen[0], box, -0.1 * self.g) for box in outlines):
                chosen = None
            if chosen:
                self.pins.append(chosen)
            else:
                marks.append(Stroke([a, b]))
        self.cond = [c for c in self.cond if c[2]]
        self.leads = []
        self.art += marks

    def cluster(self) -> None:
        """Bodies: marks that touch, then pieces of one symbol drawn apart."""
        eps = 0.1 * self.g
        self._crystals()
        sheet = [s for s in self.art if self._sheet(s)]
        if sheet:                                              # the frame round the page
            self.out.graphics += sheet
            self.art = [s for s in self.art if s not in sheet]
        art, pending, leads = list(self.art), self.leads, []
        loose = []
        for a, b in pending:             # a lead is a pin only when its other end rests on a body
            # (on a thick bar it stops at the bar's edge, half the bar's width from its middle line)
            (leads if any(stroke_dist(b, s) < eps + s.width / 2 for s in art) else loose).append((a, b))
        art += [Stroke([a, b]) for a, b in loose]
        self.leads = leads
        sets = _Sets(len(art))
        boxes = [s.box for s in art]
        for i in range(len(art)):
            for j in range(i + 1, len(art)):
                if box_gap(boxes[i], boxes[j]) < eps and sets.find(i) != sets.find(j):
                    if any(stroke_dist(p, art[j]) < eps for p in art[i].points) \
                            or any(stroke_dist(p, art[i]) < eps for p in art[j].points):
                        sets.join(i, j)
        self.bodies = [b for body in self._gather([[art[i] for i in grp] for grp in sets.groups()]) for b in self._copies(body)]

    def _sheet(self, s: Stroke) -> bool:
        """The frame round the page."""
        x0, y0, x1, y1 = s.box
        return s.closed and x1 - x0 > 0.7 * self.page.width and y1 - y0 > 0.7 * self.page.height

    def _copies(self, marks: list[Stroke]) -> list[list[Stroke]]:
        """Capacitors side by side, or test points in a column, set so close that they were gathered as one: the
        same marks over and over, each time at contacts of their own."""
        g = self.g
        if len(marks) < 4 or max(bounds(marks)[2] - bounds(marks)[0], bounds(marks)[3] - bounds(marks)[1]) > 30 * g:
            return [marks]
        box = bounds(marks)
        tips = [p for a, b, _ in self.cond for p in (a, b)] + [b for _, b in self.leads] + [b for _, b in self.pins]
        tips = {p for p in tips if box_dist(p, box) < 0.1 * g and min(stroke_dist(p, s) for s in marks) < 0.1 * g}
        for i in (0, 1):
            at: list[float] = []
            for v in sorted(p[i] for p in tips):
                if not at or v - at[-1] > 0.3 * g:
                    at.append(v)
            if len(at) < 2:
                continue
            groups: list[list[Stroke]] = [[] for _ in at]
            for s in marks:
                mid = (s.box[i] + s.box[2 + i]) / 2
                groups[min(range(len(at)), key=lambda k: abs(at[k] - mid))].append(s)

            def shape(k):
                return sorted((len(s.points), *(round(v - (at[k] if n % 2 == i else 0), 3) for n, v in enumerate(s.box)))
                              for s in groups[k])

            def alike(a, b):
                left = list(b)
                for one in a:
                    same = next((o for o in left if all(abs(x - y) < 0.12 * g for x, y in zip(one[1 + i::2], o[1 + i::2]))
                                 and abs((one[3 - i + 1] - one[1 - i + 1]) - (o[3 - i + 1] - o[1 - i + 1])) < 0.12 * g), None)
                    if same is None:
                        return False
                    left.remove(same)
                return not left

            shapes = [shape(k) for k in range(len(at))]
            if not all(len(s) == len(shapes[0]) for s in shapes) or not all(alike(shapes[0], s) for s in shapes[1:]):
                continue
            contacts = [sum(abs(p[i] - v) < 0.3 * g for p in tips) for v in at]
            plates = {tuple(round(v / (0.1 * g)) for v in s.box) for s in groups[0]}
            pair = len(plates) == 2 and all(s.box[2 + i] - s.box[i] > 2 * (s.box[3 - i] - s.box[1 - i]) for s in groups[0])
            if len(set(contacts)) == 1 and (contacts[0] == 2 and pair or contacts[0] == 1 and len(marks) >= 8 * len(at)):
                return groups
        return [marks]

    def _crystals(self) -> None:
        """A small box between two bars drawn from grid point to grid point: the bars are a crystal's plates."""
        g = self.g
        ends = Counter(p for a, b, _ in self.cond for p in (a, b))
        bars = [(k, a, b) for k, (a, b, sure) in enumerate(self.cond)
                if not sure and ends[a] == ends[b] == 1 and math.dist(a, b) < 4 * g]
        gone = set()
        for s in [s for s in self.art if is_rect(s) and max(s.box[2] - s.box[0], s.box[3] - s.box[1]) < 4 * g] if bars else ():
            x0, y0, x1, y1 = s.box
            for i, (low, high) in ((0, (x0, x1)), (1, (y0, y1))):
                mid, tall = (s.box[1 - i] + s.box[3 - i]) / 2, s.box[3 - i] - s.box[1 - i]
                two = [[k for k, a, b in bars if abs(a[i] - b[i]) < 0.02 and 0 < way * (a[i] - edge) < 1.1 * g
                        and abs((a[1 - i] + b[1 - i]) / 2 - mid) < 0.15 * g and math.dist(a, b) > 0.8 * tall]
                       for way, edge in ((-1, low), (1, high))]
                if len(two[0]) == len(two[1]) == 1:
                    gone |= {two[0][0], two[1][0]}
        self.art += [Stroke([a, b]) for k, (a, b, _) in enumerate(self.cond) if k in gone]
        self.cond = [c for k, c in enumerate(self.cond) if k not in gone]

    def _gather(self, bodies: list[list[Stroke]]) -> list[list[Stroke]]:
        g = self.g

        def size(b):
            return b[2] - b[0], b[3] - b[1]

        boxes = [bounds(b) for b in bodies]
        bar = [min(size(b)) < g and max(size(b)) > max(2.5 * min(size(b)), 0.02 * g) for b in boxes]
        tips = [p for a, b, _ in self.cond for p in (a, b)] + [b for _, b in self.leads] + [b for _, b in self.pins]
        own = [sum(1 for t in tips if box_dist(t, x) < 0.1 * g and min(stroke_dist(t, s) for s in b) < 0.1 * g)
               for x, b in zip(boxes, bodies)]
        sets = _Sets(len(bodies))
        for i in range(len(bodies)):
            for j in range(i + 1, len(bodies)):
                a, b = boxes[i], boxes[j]
                gap = box_gap(a, b)
                if len(bodies[i]) == 1 and self.mates.get(id(bodies[i][0])) in {id(s) for s in bodies[j]}:
                    sets.join(i, j)
                    continue
                if gap > 1.6 * g:                              # a battery's plates stand 1.4 steps apart
                    continue
                plates = False
                if bar[i] and bar[j] and max(*size(a), *size(b)) <= 8 * g:
                    # parallel bars centred on one axis: capacitor plates, or a battery's long and short
                    # plates (ground symbols, whose bars also shorten, are already taken out)
                    va, vb = size(a)[1] > size(a)[0], size(b)[1] > size(b)[0]
                    off = abs(a[1] + a[3] - b[1] - b[3]) if va else abs(a[0] + a[2] - b[0] - b[2])
                    la, lb = max(size(a)), max(size(b))
                    plates = off < 0.2 * g and gap > 0.02 and va == vb and min(la, lb) > 0.4 * max(la, lb)
                # the little rings that a connector's pins end in stand on its outline, however long that is
                ring = any(len(bodies[k]) == 1 and bodies[k][0].curved and bodies[k][0].closed and max(size(boxes[k])) < 0.7 * g
                           and any(s.closed and not s.curved for s in bodies[o]) for k, o in ((i, j), (j, i)))
                if plates or ring and gap < 0.3 * g or gap < 0.45 * g and (min(own[i], own[j]) < 2 or box_in(a, b, 0.1 * g) or box_in(b, a, 0.1 * g)) \
                        and max(*size(a), *size(b)) < 12 * g:
                    sets.join(i, j)
        groups = [([s for i in grp for s in bodies[i]], sum(own[i] for i in grp)) for grp in sets.groups()]
        groups.sort(key=lambda b: -(size(bounds(b[0]))[0] * size(bounds(b[0]))[1]))
        out: list[list[Stroke]] = []
        for marks, touched in groups:                          # what lies within an outline is part of it
            box = bounds(marks)
            for body in out:
                frame = bounds(body)
                if box_in(box, frame, 0.1 * g) and (max(size(frame)) < 12 * g and not any(is_rect(s) for s in body)
                                                    or not touched and max(size(box)) < 8 * g):
                    body += marks
                    break
            else:
                out.append(marks)
        return out

    def _number_by(self, a: P, b: P) -> bool:
        """Whether a pin number stands beside the stroke a-b."""
        g = self.g
        n = math.dist(a, b) or 1.0
        ux, uy = (b[0] - a[0]) / n, (b[1] - a[1]) / n
        for t in self.texts:
            if re.fullmatch(r"[A-Z]{0,2}\d{1,3}", t.text):
                dx, dy = t.center[0] - a[0], t.center[1] - a[1]
                along = dx * ux + dy * uy
                across = abs(dx * uy - dy * ux)
                if 0 < along < n and across < 1.4 * g:
                    return True
                if n <= along <= n + 1.8 * g and across < 1.3 * g:
                    return True
        return False

    def contacts(self) -> None:
        """Pins: grid strokes that end on a body, and leads."""
        g, eps = self.g, 0.12 * self.g
        bodies = [Part(art) for art in self.bodies]
        boxes = [p.box for p in bodies]
        rects = [next((s for s in p.art if is_rect(s) and min(s.box[2] - s.box[0], s.box[3] - s.box[1]) > 1.6 * g), None)
                 for p in bodies]
        tips = [p for a, b, _ in self.cond for p in (a, b)] + [b for _, b in self.leads] + [b for _, b in self.pins]
        for i, rect in enumerate(rects):
            if rect is not None and (len(bodies[i].art) == 1 or all(
                    s is rect or box_in(s.box, rect.box, -0.3 * g) for s in bodies[i].art)):
                held = [q for j, q in enumerate(bodies) if j != i and box_in(boxes[j], rect.box)
                        and sum(1 for t in tips if box_dist(t, boxes[j]) < eps) > 1]
                if len(held) > 1 and self._is_part(rect.box):  # gates drawn inside their IC
                    for q in held:
                        bodies[i].art = bodies[i].art + q.art
                        q.art = []
                    inside_ = [(a, b) for a, b, sure in self.cond if not sure and box_in(bounds([Stroke([a, b])]), rect.box, eps)]
                    bodies[i].art = bodies[i].art + [Stroke([a, b]) for a, b in inside_]
                    self.cond = [c for c in self.cond if (c[0], c[1]) not in inside_]
                    self.leads = [v for v in self.leads if not box_in(bounds([Stroke(list(v))]), rect.box, eps)]
                elif len(held) > 1:                            # a frame around a group of parts
                    self.out.graphics += bodies[i].art
                    bodies[i].art = []
        rects = [r for r, p in zip(rects, bodies) if p.art]
        boxes = [b for b, p in zip(boxes, bodies) if p.art]
        bodies = [p for p in bodies if p.art]
        # Strokes wholly inside a drawn outline (a transistor's bars) belong to it.
        kept = []
        for a, b, sure in self.cond:
            home = None
            for p, box, rect in zip(bodies, boxes, rects):
                w, h = box[2] - box[0], box[3] - box[1]
                if not sure and rect is None and max(w, h) < 9 * g and min(w, h) > 0.6 * g \
                        and inside(a, box, 0.06 * g) and inside(b, box, 0.06 * g):
                    home = p
                    break
            if home is None:
                kept.append((a, b, sure))
            else:
                home.art.append(Stroke([a, b]))
        self.cond = sorted(set(kept))
        degree = Counter(p for a, b, _ in self.cond for p in (a, b))
        degree.update(self.snap(a) for a, _ in self.leads)
        degree.update(p.pins[0].at for p in self.ladders)

        def whole(a, b):
            """Nothing joins a-b between its ends: no stroke ends there and no junction dot sits there."""
            return not any(seg_dist(q, a, b) < eps < min(math.dist(q, a), math.dist(q, b))
                           for q in list(degree) + list(self.dots))

        taken = set()

        def extend(inner, at):
            """Where the pin really ends, when the symbol drew a short lead before it."""
            for k, (c, d, sure) in enumerate(self.cond):
                if not sure and k not in taken and at in (c, d):
                    far = d if at == c else c
                    ahead = (at[0] - inner[0]) * (far[0] - at[0]) + (at[1] - inner[1]) * (far[1] - at[1])
                    if ahead > 0.9 * math.dist(at, inner) * math.dist(far, at) and math.dist(at, far) < 6.5 * g \
                            and math.dist(at, inner) < 2.5 * g and at not in self.dots and degree[at] <= 2 and whole(at, far) \
                            and (self.wire_color is not None
                                 or self._number_by(at, far) and not self._number_by(inner, at)):
                        taken.add(k)
                        return far
            return at

        for outer, inner in self.pins:
            near = [(min(stroke_dist(inner, s) for s in p.art), k) for k, p in enumerate(bodies)
                    if box_dist(inner, boxes[k]) < 2.5 * eps]
            if near and min(near)[0] < 2.5 * eps:
                bodies[min(near)[1]].pins.append(Pin(outer, inner))
            for p, box in zip(bodies, boxes):                  # a symbol sitting right on that pin's end
                if box_dist(outer, box) < eps and min(stroke_dist(outer, s) for s in p.art) < eps \
                        and not any(math.dist(q.at, outer) < eps for q in p.pins):
                    p.pins.append(Pin(outer, outer))
        for p, rect in zip(bodies, rects):
            box = p.box
            thick = max(s.width for s in p.art) / 2             # a lead stops at a thick bar's edge
            for a, b in self.leads:
                if box_dist(b, box) < eps + thick and min(stroke_dist(b, s) - s.width / 2 for s in p.art) < eps:
                    at = extend(b, self.snap(a))
                    p.pins.append(Pin(at, b))
            found = []
            for k, (a, b, sure) in enumerate(self.cond):
                for inner, outer in ((a, b), (b, a)):
                    d = min(stroke_dist(inner, s) for s in p.art) if box_dist(inner, box) < 0.3 * g else g
                    if box_dist(inner, box) > eps and d > 0.3 * g:
                        continue
                    touch = d < eps or (d < 0.3 * g and not sure and self._number_by(a, b))
                    if touch and rect is not None:
                        near = ((inner[0] * 3 + outer[0]) / 4, (inner[1] * 3 + outer[1]) / 4)
                        touch = not inside(near, rect.box, -0.05 * g)
                    # a pad drawn within the outline: a stroke whose end inside meets nothing
                    within = rect is not None and not touch and inside(inner, rect.box, -0.3 * g) and degree[inner] == 1
                    if touch or within:
                        found.append((k, inner, outer, sure))
                        break
            for k, inner, outer, sure in found:
                if any(min(math.dist(q.at, inner), math.dist(q.inner, inner)) < eps
                       or not sure and math.dist(q.inner, outer) < eps for q in p.pins):
                    continue
                if not sure and k not in taken and math.dist(inner, outer) < 6.5 * g and whole(inner, outer):
                    taken.add(k)
                    p.pins.append(Pin(extend(inner, outer), inner))
                else:
                    p.pins.append(Pin(inner, inner))
            if not p.pins:               # drawn with its own lead, ending on the grid
                tips = [self.snap(q) for s in p.art if not s.closed for q in (s.points[0], s.points[-1])
                        if self.on_grid(q) and degree[self.snap(q)]]
                p.pins = [Pin(q, q) for q in dict.fromkeys(tips)]
        self.wires = []
        for k, (a, b, sure) in enumerate(self.cond):
            if k in taken:
                continue
            if sure or self.wire_color is None:
                self.wires.append((a, b))
                continue
            mark = Stroke([a, b])                              # in another colour than the wires: part of a symbol
            home = next((p for p in bodies if box_dist(a, p.box) < eps and box_dist(b, p.box) < eps), None)
            if home:
                home.art.append(mark)
            else:
                self.out.graphics.append(mark)
        self.bodies = self._complete(bodies)
        for p in self.bodies:
            p.kind = self._kind(p, next((s for s in p.art if is_rect(s)
                                         and min(s.box[2] - s.box[0], s.box[3] - s.box[1]) > 1.6 * g), None))

    def _complete(self, bodies: list[Part]) -> list[Part]:
        """A mark that touches no wire belongs to the symbol beside it: a switch's arm, an LED's arrows."""
        g = self.g

        def small(p):
            x0, y0, x1, y1 = p.box
            return max(x1 - x0, y1 - y0) < 12 * g

        for p in bodies:
            if p.pins or not p.art or not small(p):
                continue
            near = sorted((box_gap(p.box, q.box), k) for k, q in enumerate(bodies)
                          if q.pins and q.art and small(q) and box_gap(p.box, q.box) < 1.1 * g)
            if not near:
                continue
            single = [k for _, k in near if len(bodies[k].pins) == 1]
            for k in single if len(single) > 1 else [near[0][1]]:
                q = bodies[k]
                p.art, p.pins = p.art + q.art, p.pins + q.pins
                q.art, q.pins = [], []
        return [p for p in bodies if p.art]

    def _cathode(self, p: Part) -> Pin | None:
        """The pin a two-pin part's triangle points at: a diode's or an LED's cathode. None when the part has no
        such triangle, or two pointing opposite ways (a bidirectional TVS)."""
        if len(p.pins) != 2:
            return None
        a, b = p.pins[0].inner, p.pins[1].inner
        n = math.dist(a, b)
        if n < 1e-6:
            return None
        ux, uy = (b[0] - a[0]) / n, (b[1] - a[1]) / n
        tris = []
        for s in p.art:
            corners = list(dict.fromkeys((round(q[0], 3), round(q[1], 3)) for q in s.points))
            if s.closed and len(corners) == 3:
                (x1, y1), (x2, y2), (x3, y3) = corners
                area = abs((x2 - x1) * (y3 - y1) - (x3 - x1) * (y2 - y1)) / 2
                tris.append((area, corners))
        if not tris:
            return None
        tris.sort(reverse=True)
        big = [t for t in tris if t[0] > 0.5 * tris[0][0]]
        ways = set()
        for _, corners in big:
            along = sorted(((q[0] - a[0]) * ux + (q[1] - a[1]) * uy) for q in corners)
            size = along[2] - along[0]
            if size < 0.3 * self.g:
                return None
            if along[1] - along[0] < 0.15 * size:
                ways.add(1)                                    # base towards a, tip towards b
            elif along[2] - along[1] < 0.15 * size:
                ways.add(0)
            else:
                return None
        if len(ways) != 1:
            return None
        return p.pins[ways.pop()]

    def _kind(self, p: Part, rect) -> str:
        x0, y0, x1, y1 = p.box
        if len(p.pins) == 2:
            if len(p.art) == 1 and is_rect(p.art[0]):
                return "R" if min(x1 - x0, y1 - y0) < 2.2 * self.g else "box"
            if all(s.curved and not s.closed for s in p.art):
                return "L"
            if len(p.art) == 2 and all(len(s.points) == 2 for s in p.art):
                return "C"
            if len(p.art) == 2 and all(is_rect(s) for s in p.art) and self._plates(*(s.box for s in p.art)):
                return "C"
            if len(p.art) == 1 and len(p.art[0].points) > 5 and not p.art[0].closed:
                return "R"                                     # a zigzag
            if self._zigzag(p.art, self.g):
                return "R"                                     # plotters often split each resistor segment
            return ""
        return "box" if rect is not None else ""

    def _plates(self, a, b) -> bool:
        """Two bars side by side, drawn as boxes: a capacitor."""
        for i in (0, 1):
            wide, other = a[2 + i] - a[i], b[2 + i] - b[i]
            thick = max(a[3 - i] - a[1 - i], b[3 - i] - b[1 - i])
            if min(wide, other) > max(2 * thick, 0.8 * max(wide, other)) and abs(a[i] + a[2 + i] - b[i] - b[2 + i]) < 0.3 * self.g:
                return True
        return False

    def _recover_switches(self) -> None:
        """Rejoin a four-terminal pushbutton when its colored contacts were split from its artwork.

        Some PDF plotters change stroke color partway through a symbol. `pins_by_colour` then sees the
        switch's leads as artwork, although the four numbered wire ends still identify its terminals.
        Use the nearby reference/value and those four geometric wire ends to recover the component.
        """
        g = self.g
        refs = [t for i, t in enumerate(self.texts)
                if i not in self.used and re.fullmatch(r"SW\d+", t.text)]
        endpoints = list(dict.fromkeys(p for wire in self.wires for p in wire))
        numbers = [(i, t) for i, t in enumerate(self.texts)
                   if i not in self.used and t.text in {"1", "2", "3", "4"}]
        for ref in refs:
            candidates = []
            for i, t in enumerate(self.texts):
                if i in self.used or "PUSHBUTTON" not in t.text.upper():
                    continue
                if box_gap(ref.box, t.box) <= 5 * g:
                    candidates.append((i, t))
            if not candidates:
                continue
            value_i, value = min(candidates, key=lambda it: box_gap(ref.box, it[1].box))
            nearby = [(i, t) for i, t in numbers if i not in self.used
                      if box_dist(t.center, (min(ref.x, value.x) - 14 * g,
                                             min(ref.y, value.y) - 14 * g,
                                             max(ref.x, value.x) + 14 * g,
                                             max(ref.y, value.y) + 14 * g)) == 0]
            selected = {}
            for i, t in nearby:
                at = min(endpoints, key=lambda p: math.dist(t.center, p), default=None)
                if at is None or math.dist(t.center, at) > 1.35 * g:
                    continue
                old = selected.get(t.text)
                if old is None or math.dist(t.center, at) < old[0]:
                    selected[t.text] = (math.dist(t.center, at), i, at)
            if set(selected) != {"1", "2", "3", "4"}:
                continue
            ats = [selected[n][2] for n in "1234"]
            if len(set(ats)) != 4:
                continue
            box = (min(p[0] for p in ats), min(p[1] for p in ats),
                   max(p[0] for p in ats), max(p[1] for p in ats))
            if box_gap(ref.box, box) > 4 * g or box_gap(value.box, box) > 4 * g:
                continue
            cx, cy = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
            icon = []
            for body in self.bodies:
                if body.pins:
                    continue
                if any(box_dist(((s.box[0] + s.box[2]) / 2, (s.box[1] + s.box[3]) / 2),
                                (box[0] - 0.6 * g, box[1] - 0.6 * g,
                                 box[2] + 0.6 * g, box[3] + 0.6 * g)) == 0
                       and math.dist(((s.box[0] + s.box[2]) / 2, (s.box[1] + s.box[3]) / 2),
                                     (cx, cy)) < 4 * g for s in body.art):
                    icon.append(body)
            art = [s for body in icon for s in body.art]
            if sum(s.closed and s.curved for s in art) < 2 or not any(not s.curved for s in art):
                continue
            pins = []
            for number in "1234":
                at = selected[number][2]
                dx, dy = cx - at[0], cy - at[1]
                distance = math.hypot(dx, dy) or 1
                inner = (at[0] + dx / distance * min(g, distance * 0.5),
                         at[1] + dy / distance * min(g, distance * 0.5))
                pins.append(Pin(at, inner, number))
                self.used.add(selected[number][1])
            self.bodies = [body for body in self.bodies if body not in icon]
            self.bodies.append(Part(art, pins, kind="box"))

    @staticmethod
    def _zigzag(strokes: list[Stroke], g: float) -> bool:
        """Whether separate straight strokes make one open, alternating resistor zigzag."""
        if len(strokes) < 4 or any(s.closed or s.curved or len(s.points) != 2 for s in strokes):
            return False
        points = {}
        edges = []
        for s in strokes:
            a, b = (tuple(round(v / (0.03 * g)) for v in p) for p in s.points)
            points.setdefault(a, s.points[0])
            points.setdefault(b, s.points[1])
            edges.append((a, b))
        near = defaultdict(list)
        for i, (a, b) in enumerate(edges):
            near[a].append((i, b))
            near[b].append((i, a))
        ends = [p for p, links in near.items() if len(links) == 1]
        if len(ends) != 2 or any(len(links) != 2 for p, links in near.items() if p not in ends):
            return False
        path, used, p = [points[ends[0]]], set(), ends[0]
        while len(used) < len(edges):
            nxt = next(((i, q) for i, q in near[p] if i not in used), None)
            if nxt is None:
                return False
            i, p = nxt
            used.add(i)
            path.append(points[p])
        if p != ends[1]:
            return False
        if min(abs(path[0][0] - path[-1][0]), abs(path[0][1] - path[-1][1])) > 0.1 * g:
            return False
        if max(abs(path[0][0] - path[-1][0]), abs(path[0][1] - path[-1][1])) < 3 * g:
            return False
        directions = [(b[0] - a[0], b[1] - a[1]) for a, b in zip(path, path[1:])]
        for dx, dy in directions:
            if min(abs(dx), abs(dy)) < 0.25 * g or max(abs(dx), abs(dy)) > 2.5 * g or \
                    not 0.45 <= abs(dx / dy) <= 2.2:
                return False
        return all(abs(a[0] * b[1] - a[1] * b[0]) > 0.2 * g * g
                   for a, b in zip(directions, directions[1:]))

    # --- names

    def _free(self, test=lambda t: True) -> list[int]:
        return [i for i, t in enumerate(self.texts) if i not in self.used and test(t)]

    def buses(self) -> None:
        """Open lines that several wires run straight into, with no pin between."""
        rest = []
        for b in self.bodies:
            boxes, b = self._apart_boxes(b)
            rest += boxes
            if not b.art:
                continue
            pieces = self._apart_symbols(b)
            if len(pieces) > 1:                                # supply symbols side by side, not a bus
                rest += pieces
                continue
            plain = [q for q in b.pins if math.dist(q.at, q.inner) < 0.2 * self.g]
            if len(plain) > 2 and len(plain) > 0.7 * len(b.pins) and not any(s.closed or s.curved for s in b.art):
                self.out.graphics += b.art
            else:
                rest.append(b)
        self.bodies = rest

    def _apart_boxes(self, body: Part) -> tuple[list[Part], Part]:
        """Two-pin boxes (resistors) stacked so close that they were gathered as one body: each box with a pin on
        two opposite sides, touched by nothing else and inside no other outline (a resistor network's), is a part
        of its own. The rest of the body, a ground symbol beside them, stays one."""
        g, eps = self.g, 0.12 * self.g
        if len(body.pins) < 3:
            return [], body
        out, art, pins = [], list(body.art), list(body.pins)
        for r in [s for s in body.art if is_rect(s) and max(s.box[2] - s.box[0], s.box[3] - s.box[1]) < 4 * g]:
            x0, y0, x1, y1 = r.box
            mine = [p for p in pins if box_dist(p.inner, r.box) < eps]
            if len(mine) != 2 or any(s is not r and (s.closed and box_in(r.box, s.box) or
                                                     any(stroke_dist(q, r) < eps for q in s.points) or
                                                     any(stroke_dist(q, s) < eps for q in r.points)) for s in body.art):
                continue
            (ax, ay), (bx, by) = sorted(p.inner for p in mine)
            level = abs(ay - by) < eps and abs(ax - x0) < eps and abs(bx - x1) < eps
            upright = abs(ax - bx) < eps and {min(ay, by) - y0 < eps, y1 - max(ay, by) < eps} == {True}
            if level or upright:
                part = Part([r], mine)
                part.kind = self._kind(part, r)
                out.append(part)
                art = [s for s in art if s is not r]
                pins = [p for p in pins if p not in mine]
        if not out or bool(art) != bool(pins):                 # marks without a pin, or pins without a mark: not that
            return [], body
        return out, Part(art, pins, kind=body.kind)

    def ports(self) -> None:
        """One contact and a name, no designator: a supply or ground symbol, or a port."""
        g = self.g
        for part in self.ladders:
            # bars shrinking away from a wire are a ground, whatever text is nearest: it takes a ground's
            # name (GND, VSS, ...) or none, never a signal's printed beside it
            i = self._net_text(part, ground=True)
            if i is None or not GROUND.search(self.texts[i].text) or not self._name_net(part, ground=True):
                self.out.names.append(NetName("GND", part.pins[0].at, "power", 0, part.art))
                self.out.warnings.append({"kind": "ground_symbol_without_a_name", "taken_as": "GND",
                                          "at_mm": [round(v, 1) for v in part.box[:2]]})
        # A bar across the end of a grid stroke is a supply symbol drawn as two strokes.
        ends = Counter(q for w in self.wires for q in w)
        ends.update(pin.at for b in self.bodies for pin in b.pins)
        drop = set()
        for k, (a, b) in enumerate(self.wires):
            mid = ((a[0] + b[0]) / 2, (a[1] + b[1]) / 2)
            m = self.snap(mid)
            if math.dist(a, b) > 4.5 * g or ends[a] != 1 or ends[b] != 1 or not self.on_grid(mid) or not ends[m]:
                continue
            part = Part([Stroke([a, b])], [Pin(m, m)])
            rungs = [body for body in self.bodies if not body.pins and box_gap(body.box, part.box) < 0.6 * g
                     and max(body.box[2] - body.box[0], body.box[3] - body.box[1]) < 3 * g]
            for body in rungs:                                 # the smaller rungs of a ground symbol
                part.art = part.art + body.art
            if self._name_net(part):
                drop.add(k)
                self.bodies = [body for body in self.bodies if body not in rungs]
        self.wires = [w for k, w in enumerate(self.wires) if k not in drop]
        self.bodies = [b for b in self.bodies if len({pin.at for pin in b.pins}) != 1 or not self._name_net(b)]
        for b in [b for b in self.bodies if len({pin.at for pin in b.pins}) == 1 and self._points_away(b)]:
            self.bodies.remove(b)                              # an arrowhead with its name hidden
            self.out.names.append(NetName("GND", b.pins[0].at, "power", 0, b.art))
            self.out.warnings.append({"kind": "ground_symbol_without_a_name", "taken_as": "GND",
                                      "at_mm": [round(v, 1) for v in b.box[:2]]})

    def _apart_symbols(self, body: Part) -> list[Part]:
        """Supply symbols drawn side by side, close enough to be gathered as one body: separate pieces,
        each touching one contact and each with a net name of its own, are separate symbols."""
        g, eps = self.g, 0.1 * self.g
        ats = {pin.at for pin in body.pins}
        if len(ats) < 2 or len(ats) != len(body.pins) or len(body.pins) > 16:
            return [body]
        if body.kind in ("R", "C", "L") and any(box_gap(self.texts[i].box, body.box) < 2.3 * g for i in self._free(
                lambda t: re.fullmatch(body.kind + r"\d{1,4}[A-Z]?", t.text))):
            return [body]                                      # the plates of C109, not two supply bars
        # each stroke belongs to the contact it touches; strokes touching none follow the strokes they touch
        owner: list[int | None] = []
        for st in body.art:
            mine = {k for k, pin in enumerate(body.pins)
                    if stroke_dist(pin.inner, st) < eps or stroke_dist(pin.at, st) < eps}
            if len(mine) > 1:
                return [body]
            owner.append(mine.pop() if mine else None)
        first = list(owner)

        def across(st, k):
            """How far the stroke's middle lies off the axis of symbol k: from its contact through the
            middle of the strokes that touch that contact."""
            at = body.pins[k].at
            mine = [q for o, own in zip(body.art, first) if own == k for q in o.points]
            cx, cy = sum(q[0] for q in mine) / len(mine), sum(q[1] for q in mine) / len(mine)
            dx, dy = cx - at[0], cy - at[1]
            n = math.hypot(dx, dy)
            mx, my = (st.points[0][0] + st.points[-1][0]) / 2, (st.points[0][1] + st.points[-1][1]) / 2
            if n < eps:
                return math.dist((mx, my), at)
            return abs((mx - at[0]) * dy - (my - at[1]) * dx) / n

        changed = True
        while changed and None in owner:
            changed = False
            for i, st in enumerate(body.art):
                if owner[i] is not None:
                    continue
                by = {owner[j] for j, o in enumerate(body.art) if owner[j] is not None and
                      (any(stroke_dist(q, o) < eps for q in st.points) or any(stroke_dist(q, st) < eps for q in o.points))}
                if len(by) > 1:
                    # symbols stacked tip to tip (OrCAD's off-page chevrons): the one whose axis it lies on
                    if any(k not in first for k in by):
                        return [body]
                    near = sorted((across(st, k), k) for k in by)
                    if near[0][0] > 0.5 * near[1][0]:
                        return [body]
                    by = {near[0][1]}
                if by:
                    owner[i], changed = by.pop(), True
        for i, st in enumerate(body.art):                      # strokes touching nothing: the nearest axis
            if owner[i] is None and all(k in first for k in range(len(body.pins))):
                near = sorted((across(st, k), k) for k in range(len(body.pins)))
                if near[0][0] <= 0.5 * near[1][0] and near[0][0] < g:
                    owner[i] = near[0][1]
        if None in owner:
            return [body]
        pieces = []
        for k, pin in enumerate(body.pins):
            art = [st for st, o in zip(body.art, owner) if o == k]
            box = bounds(art) if art else None
            label = len(art) == 1 and art[0].closed               # a label's outline is as long as its name
            if not art or max(box[2] - box[0], box[3] - box[1]) > 4 * g and not label:
                return [body]
            pieces.append(Part(art, [pin]))
        if len(pieces) != len(body.pins):
            return [body]
        names = [self._net_text(q) for q in pieces]
        if None in names or len(set(names)) != len(names):
            return self._named_by_rows(body, pieces)
        return pieces

    def _named_by_rows(self, body: Part, pieces: list[Part]) -> list[Part]:
        """Symbols stacked in a row, each wanting the same nearest text: each takes, once, the text that
        lies on its own axis (a long name in one row can reach nearer the next row's symbol)."""
        g = self.g
        costs = []
        for k, q in enumerate(pieces):
            at = q.pins[0].at
            pts = [p for s in q.art for p in s.points]
            cx, cy = sum(p[0] for p in pts) / len(pts), sum(p[1] for p in pts) / len(pts)
            dx, dy = cx - at[0], cy - at[1]
            n = math.hypot(dx, dy)
            if n < 0.1 * g:
                return [body]
            # a port's name can stand off its flat back by up to the port's own length
            reach = max(2.3 * g, max(q.box[2] - q.box[0], q.box[3] - q.box[1])) if self._pointed(q) else 2.3 * g
            for i in self._free(lambda t: len(t.text) > 1 and not t.text[0].isdigit() and " " not in t.text
                                and not FOOTPRINT.fullmatch(t.text)
                                and (not REF.fullmatch(t.text) or self._port_like_others(q))):
                t = self.texts[i]
                gap = box_gap(t.box, q.box)
                c = t.center
                ahead = ((c[0] - at[0]) * dx + (c[1] - at[1]) * dy) / n
                off = abs((c[0] - at[0]) * dy - (c[1] - at[1]) * dx) / n
                if gap <= reach and ahead > 0 and off < 0.9 * g:
                    costs.append((off + 0.2 * gap, k, i))
        taken, chosen = set(), {}
        for _, k, i in sorted(costs):
            if k not in chosen and i not in taken:
                chosen[k] = i
                taken.add(i)
        if len(chosen) != len(pieces):
            return [body]
        for k, q in enumerate(pieces):
            q.name_text = chosen[k]
        return pieces

    def _points_away(self, p: Part) -> bool:
        """A triangle whose base faces the contact and whose tip is the farthest point from it."""
        pts = {(round(q[0], 2), round(q[1], 2)) for s in p.art for q in s.points}
        x0, y0, x1, y1 = p.box
        if any(s.curved for s in p.art) or not 3 <= len(pts) <= 6 or max(x1 - x0, y1 - y0) > 4 * self.g:
            return False
        if not any(s.closed or len(s.points) > 3 for s in p.art):
            return False
        # from the contact, or from where its lead meets the symbol
        return any(self._away_from(pts, at) for at in dict.fromkeys((p.pins[0].at, p.pins[0].inner)))

    def _away_from(self, pts, at) -> bool:
        for tip in pts:
            dx, dy = tip[0] - at[0], tip[1] - at[1]
            n = math.hypot(dx, dy)
            if n > 0.4 * self.g and min(abs(dx), abs(dy)) < 0.05:
                along = [((q[0] - at[0]) * dx + (q[1] - at[1]) * dy) / n for q in pts if q != tip]
                across = [((q[0] - at[0]) * dy - (q[1] - at[1]) * dx) / n for q in pts]
                if max(along) < 0.6 * n and min(along) > -0.1 * n and abs(min(across) + max(across)) < 0.1 * self.g:
                    return True
        return False

    def _name_net(self, part: Part, ground: bool = False) -> bool:
        i = self._net_text(part, ground)
        if i is None:
            return False
        t = self.texts[i]
        pin = part.pins[0]
        at = pin.at
        if pin.at != pin.inner and self.on_grid(pin.inner):
            at = self.snap(pin.inner)
            self.wires.append((pin.at, at))
        elif math.dist(pin.at, pin.inner) > 3 * self.g:        # a wire up to a symbol off the grid: to the last point on it
            k = math.floor(math.dist(pin.at, pin.inner) / self.g + 0.05) * self.g / math.dist(pin.at, pin.inner)
            last = tuple(a + (b - a) * k for a, b in zip(pin.at, pin.inner))
            if self.on_grid(last):
                at = self.snap(last)
                self.wires.append((pin.at, at))
        boxed = inside(t.center, part.box) and any(s.closed for s in part.art)
        self.used.add(i)
        if t.text == "PWR_FLAG":                               # KiCad's mark for its own rule check; names nothing
            return True
        self.out.names.append(NetName(t.text, at, "port" if boxed else "power", 0, part.art, t))
        return True

    def _field_paint(self):
        """The colour of the parts' designators and values, when supply names are printed in another; else None."""
        if not hasattr(self, "_paint"):
            refs = Counter(t.color for t in self.texts if re.fullmatch(r"(?:[RCLQDU]|JP|TP|RN)\d{1,4}[A-Z]?", t.text))
            nets = Counter(t.color for t in self.texts if re.fullmatch(r"[A-Z]?GND[A-Z]?|V(?:CC|DD|SS)\w*|\+?\d+V\d*", t.text))
            color, n = refs.most_common(1)[0] if refs else (None, 0)
            self._paint = color if n >= 5 and n >= 0.8 * sum(refs.values()) and sum(nets.values()) \
                and nets[color] < 0.1 * sum(nets.values()) else None
        return self._paint

    def _net_text(self, part: Part, ground: bool = False) -> int | None:
        """The text that names the net of a one-contact symbol, or None."""
        g = self.g
        if part.name_text is not None and part.name_text not in self.used:
            return part.name_text
        x0, y0, x1, y1 = part.box
        if max(x1 - x0, y1 - y0) > 40 * g:
            return None
        if self._numbered_pin(part):
            return None
        near = []
        field = self._field_paint()
        arrow = self._points_away(part)
        if arrow:
            # KiCad prints a ground or supply symbol's name on its axis past the tip: that text is its own,
            # wherever other names stand
            i = self._beyond_tip(part, shaped=True)
            if i is not None:
                return i
        for i in self._free(lambda t: len(t.text) > 1 and not t.text[0].isdigit() and " " not in t.text
                            and not FOOTPRINT.fullmatch(t.text)):
            t = self.texts[i]
            if field is not None and t.color == field and not GROUND.search(t.text):
                continue                                       # a part's value ("JP1X2"), as its colour says
            d = box_gap(t.box, part.box)
            rail = t.text[0] == "+" and abs(t.center[0] - (x0 + x1) / 2) < g and d < max(g, t.size)
            if arrow and d > 0.8 * g and not rail and not GROUND.search(t.text):
                continue                                       # its name is hidden and this is someone else's
            if d <= 2.3 * g and not (d > 0.5 * g and self._on_wire(t, tips=False)):
                c = t.center
                # a ground symbol is named GND or the like, not by a part number printed under it
                d -= 5 * g if (ground or arrow) and GROUND.search(t.text) else 0
                near.append((d + 0.5 * min(abs(c[0] - (x0 + x1) / 2), abs(c[1] - (y0 + y1) / 2)), i))
        if not near:
            return self._beyond_tip(part)
        i = min(near)[1]
        t = self.texts[i]
        # a name printed inside a one-contact outline is the label's, even when it reads like a designator
        boxed = len(part.art) == 1 and part.art[0].closed and box_in(t.box, part.box, 0.1 * g)
        if REF.fullmatch(t.text) and not boxed and not self._port_like_others(part):
            return None
        return i

    def _numbered_pin(self, part: Part) -> bool:
        """Its one pin's number is printed along the pin and a designator beside it: a part (a mounting hole,
        a test point), whose value is no net's name. Supply symbols print neither."""
        g, pin = self.g, part.pins[0]
        if len({q.at for q in part.pins}) != 1 or math.dist(pin.at, pin.inner) < 0.5 * g:
            return False
        mid = (pin.at[0] + pin.inner[0]) / 2, (pin.at[1] + pin.inner[1]) / 2
        return any(box_gap(self.texts[i].box, (*mid, *mid)) < 0.5 * g for i in self._free(lambda t: t.text == "1")) \
            and any(box_gap(self.texts[i].box, part.box) < 2.3 * g for i in self._free(lambda t: REF.fullmatch(t.text)))

    def _port_like_others(self, part: Part) -> bool:
        """An outline with one pointed end, drawn just so round other names on the page that read like no
        designator: a port, so the name beside it (DQM0, NSCS0) is a net's too."""
        def size(p):
            return sorted((p.box[2] - p.box[0], p.box[3] - p.box[1]))

        if not hasattr(self, "_ports"):
            self._ports = []
            for p in self.bodies:
                if self._pointed(p):
                    near = [t.text for t in self.texts if box_gap(t.box, p.box) < 2.3 * self.g]
                    if near and not any(REF.fullmatch(t) for t in near):
                        self._ports.append(size(p))
        return self._pointed(part) and sum(math.dist(size(part), s) < 0.1 * self.g for s in self._ports) >= 2

    def _pointed(self, p: Part) -> bool:
        """One outline of five sides with its contact at the point or the back: a port."""
        return len(p.art) == 1 and p.art[0].closed and not p.art[0].curved and len(p.art[0].points) == 6 \
            and len({q.at for q in p.pins}) == 1 and stroke_dist(p.pins[0].inner, p.art[0]) < 0.2 * self.g

    def _beyond_tip(self, part: Part, shaped: bool = False) -> int | None:
        """A supply or ground symbol's name, printed on its axis past the tip, further than a name usually
        stands: KiCad keeps it there when the symbol is turned. Only for a stem with an arrowhead, or
        (shaped) a symbol already known to point away from its contact."""
        g = self.g
        if len(part.pins) != 1 or any(s.curved for s in part.art):
            return None
        if not shaped and (not 2 <= len(part.art) <= 4 or any(s.closed for s in part.art)):
            return None
        at = part.pins[0].at
        pts = [q for s in part.art for q in s.points]
        tip = max(pts, key=lambda q: math.dist(q, at))
        n = math.dist(tip, at)
        if not 0.5 * g < n < 3 * g or min(abs(tip[0] - at[0]), abs(tip[1] - at[1])) > 0.05:
            return None
        ux, uy = (tip[0] - at[0]) / n, (tip[1] - at[1]) / n
        across = [(q[0] - at[0]) * uy - (q[1] - at[1]) * ux for q in pts]
        heads = [s for s in part.art if any(math.dist(q, tip) < 0.05 for q in s.points)]
        if max(abs(a) for a in across) > (1.2 if shaped else 0.6) * g or abs(max(across) + min(across)) > 0.1 * g \
                or len(heads) < 2 and not shaped:
            return None                                        # not a symmetric arrowhead on the axis
        best = None
        for i in self._free(lambda t: len(t.text) > 1 and not t.text[0].isdigit() and " " not in t.text
                            and not FOOTPRINT.fullmatch(t.text) and not REF.fullmatch(t.text)):
            c = self.texts[i].center
            along = (c[0] - tip[0]) * ux + (c[1] - tip[1]) * uy
            off = abs((c[0] - at[0]) * uy - (c[1] - at[1]) * ux)
            if 0 < along <= 6 * g and off <= g:
                # the name most squarely on the axis: symbols stacked a step apart see each other's too
                key = (not GROUND.search(self.texts[i].text) if shaped else 0, off + 0.2 * along)
                if best is None or key < best[0]:
                    best = (key, i)
        return best and best[1]

    def designators(self) -> None:
        g = self.g
        refs = self._free(lambda t: REF.fullmatch(t.text) is not None and
                          re.match(r"[A-Z]+", t.text).group() in PREFIXES)
        count = Counter(self.texts[i].text for i in refs)
        for b in [b for b in self.bodies if sum(inside(self.texts[i].center, b.box) for i in refs) > 2 and len(b.pins) < 4 and self._table(b)]:
            self.bodies.remove(b)
            self.out.graphics += b.art
        bodies = [b for b in self.bodies if b.pins]
        outlines = [s.box for b in bodies for s in b.art if is_rect(s) and s.box[2] - s.box[0] > 4 * g]
        doubt = {}
        for i in refs:
            t = self.texts[i]
            doubt[i] = (0 if re.match(r"[A-Z]+", t.text).group() in PREFIXES else 3) \
                + (4 if any(box_in(t.box, o) for o in outlines) else 0) + (3 if self._on_wire(t, tips=False) else 0)
            doubt[i] += 0 if count[t.text] < 2 else 6 if count[t.text] > 2 or len(t.text) > 4 else 2          # more likely a type or the name of a pin
        for i in refs:                                         # K1 and K2 in a pair of diodes are its cathodes
            t = self.texts[i]
            if t.text in ("K1", "K2") and any(self.texts[j].text == {"K1": "K2", "K2": "K1"}[t.text]
                                              and math.dist(t.center, self.texts[j].center) < 6 * g for j in refs):
                doubt[i] += 6
        self.doubt = doubt
        cost = np.full((len(bodies), len(refs)), np.inf)
        for r, body in enumerate(bodies):
            for c, i in enumerate(refs):
                t = self.texts[i]
                d = box_gap(t.box, body.box) / g
                if d > 6:
                    continue
                prefix = re.match(r"[A-Z]+", t.text).group()
                score = doubt[i] + d + (3 if len(t.text) - len(prefix) > 3 else 0) + 0.15 * box_dist(t.center, body.box) / g
                # beside a pin stands a pin's or a net's name; but C148 over a capacitor's lead is that capacitor's
                if not (body.kind in ("R", "C", "L") and prefix == body.kind) and prefix != "TP" and \
                        any(box_dist(t.center, bounds([Stroke([pin.at, pin.inner])])) < 0.9 * g
                            for pin in body.pins if pin.at != pin.inner):
                    score += 3
                if len(body.pins) == 1 and prefix not in ("AE", "ANT", "E", "H", "J", "MP", "P", "TP", "W", "X"):
                    score += 12 if prefix in ("IC", "U", "Q", "D") else 4
                if body.kind in ("R", "C", "L"):
                    # a fuse or a ferrite bead is drawn much like an inductor
                    score += 0 if prefix[0] == body.kind else 1 if body.kind == "L" and prefix in ("F", "FB") else \
                        4 if body.kind == "R" and prefix in ("L", "F", "FB") and body.art[0].filled else 12
                elif prefix in ("R", "C", "L"):
                    score += 4 if len(body.pins) == 2 else 8
                # A reference such as U2 must win over the IC part number printed beside it.
                if prefix in PREFIXES and prefix not in ("MP", "M") and len(t.text) <= 4:
                    score -= 3
                elif len(t.text) > 4 and len(body.pins) >= 3:
                    score += 6
                cost[r, c] = score
        for r, c in assign(cost, skip=12):
            if cost[r, c] < 14:
                bodies[r].ref_at = self.texts[refs[c]]
                bodies[r].ref = bodies[r].ref_at.text
                self.used.add(refs[c])
                if bodies[r].kind in ("R", "C", "L") and bodies[r].ref[0] != bodies[r].kind:
                    bodies[r].kind = ""                        # its designator says what it is

    def _table(self, body: Part) -> bool:
        """Several long lines one above the other: a table, of what to fit for each option, say."""
        return len({round(s.points[0][1], 1) for s in body.art if len(s.points) == 2 and s.box[3] - s.box[1] < 0.1 * self.g
                    and s.box[2] - s.box[0] > 5 * self.g}) > 3

    def pin_texts(self) -> None:
        g = self.g
        for body in self.bodies:
            if not body.pins:
                continue
            rects = [s.box for s in body.art if is_rect(s)]    # two side by side make one connector
            rect = rects[0] if rects else None
            free = self._free()
            num = np.full((len(body.pins), len(free)), np.inf)
            tip = np.full((len(body.pins), len(free)), np.inf)
            nam = np.full((len(body.pins), len(free)), np.inf)
            for r, pin in enumerate(body.pins):
                dx, dy = pin.inner[0] - pin.at[0], pin.inner[1] - pin.at[1]
                length = math.hypot(dx, dy)
                if length < 1e-6:
                    x0, y0, x1, y1 = body.box
                    dx, dy = (x0 + x1) / 2 - pin.at[0], (y0 + y1) / 2 - pin.at[1]
                    flat = abs(dx) / max(x1 - x0, 0.1) > abs(dy) / max(y1 - y0, 0.1)
                    dx, dy = (dx, 0) if flat else (0, dy)
                n = math.hypot(dx, dy) or 1
                ux, uy = dx / n, dy / n
                for c, i in enumerate(free):
                    t = self.texts[i]
                    cx, cy = t.center
                    along = (cx - pin.inner[0]) * ux + (cy - pin.inner[1]) * uy
                    across = abs((cx - pin.inner[0]) * uy - (cy - pin.inner[1]) * ux)
                    if NUMBER.fullmatch(t.text):
                        if across < (1.6 if t.text[-1].isdigit() and t.text[0].isdigit() else 1.4) * g and \
                                -length - 0.1 * g <= along <= 0.1 * g:
                            num[r, c] = across + 0.2 * abs(along + length / 2) + \
                                (0 if t.text.isdigit() else 1.5 * g if t.text[-1].isdigit() else 2 * g)
                        # Many plots put pin numbers just beyond the pin tip. Match their row and side
                        # even though their text box does not overlap the pin segment.
                        outward = -((cx - pin.at[0]) * ux + (cy - pin.at[1]) * uy)
                        off_tip = abs((cx - pin.at[0]) * uy - (cy - pin.at[1]) * ux)
                        if -0.2 * g <= outward <= 1.8 * g and off_tip < 1.3 * g:
                            tip[r, c] = off_tip + 0.2 * outward + 0.1 * abs(outward - 0.5 * g)
                        if rect is None and t.text[0].isalpha() and across < 1.4 * g and \
                                -length - 0.1 * g <= along <= 0.1 * g:
                            nam[r, c] = across * 3 + 2 * g
                    lengthwise = (t.angle % 180 == 0) == (abs(ux) > 0.5)
                    start = along - (t.length / 2 if lengthwise else t.size * 0.35)
                    if (rect is None or any(inside((cx, cy), b) for b in rects)) and across < 0.75 * g and -0.2 * g < start < 2.2 * g:
                        nam[r, c] = across * 3 + abs(start)
            pairs = assign(num)
            if len(body.pins) == 2 and len(pairs) == 1:        # half numbered: the figure is something else
                pairs = []
            for r, c in pairs:
                if body.pins[r].number:                        # known already (marked.py)
                    continue
                body.pins[r].number = self.texts[free[c]].text
                self.used.add(free[c])
            if body.kind in ("R", "C", "L"):
                continue
            for r, c in assign(nam):
                if free[c] not in self.used:
                    body.pins[r].name = self.texts[free[c]].text
                    self.used.add(free[c])
            inner = [p.name for p in body.pins]
            if not any(p.number for p in body.pins) and len(set(inner)) == len(inner) \
                    and all(re.fullmatch(r"[A-Z]{0,2}\d{1,3}", n) for n in inner):
                for p in body.pins:                            # a header: its numbers stand inside the body
                    p.number, p.name = p.name, ""
            elif len(inner) >= 8 and len(set(inner)) == len(inner) and sum(bool(p.number) for p in body.pins) < 0.1 * len(inner) \
                    and all(re.fullmatch(r"\d{1,3}[A-Z]", n) for n in inner):
                for p in body.pins:                            # a connector of several rows: 1A, 1B; a stray figure is no number
                    p.number, p.name = p.name, ""
            # Some plots put pin numbers just past the tips; there they are taken last, by row, for pins the
            # page numbers nowhere else, since past the tip a page as often names the pin's net.
            bare = [r for r, p in enumerate(body.pins) if not p.number]
            if bare:
                for r, c in assign(tip[bare]):
                    if free[c] not in self.used:
                        body.pins[bare[r]].number = self.texts[free[c]].text
                        self.used.add(free[c])

    def values(self) -> None:
        g = self.g
        # In a coloured drawing the fields of parts share the designators' colour; net labels have another.
        self.field_color = None
        shown = [b.ref_at.color for b in self.bodies if b.ref_at]
        if shown and len({t.color for t in self.texts if len(t.text) > 1}) > 1:
            color = Counter(shown).most_common(1)[0][0]
            others = [t for i, t in enumerate(self.texts) if i not in self.used and t.color != color]
            if any(self._on_wire(t, tips=False) for t in others):
                self.field_color = color
        if self.field_color is None:
            self.field_color = self._field_paint()
        self.not_labels = {self.field_color} if self.field_color else set()
        numbers = {p.number for b in self.bodies for p in b.pins if p.number}
        if self.field_color:
            plain = Counter(self.texts[i].color for i in self.used if self.texts[i].text in numbers)
            self.not_labels |= {c for c, _ in plain.most_common(1)}
        parts = [b for b in self.bodies if b.ref and b.value_at is None]
        likely = {i for i, v in self.doubt.items() if v < 3}       # still free: a part number such as "CN3165"
        free = self._free(lambda t: (len(t.text) > 1 or t.text == "0") and t.text not in CASES
                          # what a bar over a word leaves of it, and the names of supply pins
                          and not re.fullmatch(r"\w?_|A?V(?:CC|DD|SS|EE)A?|[AD]?GND", t.text))
        cost = np.full((len(parts), len(free)), np.inf)
        for r, p in enumerate(parts):
            rt = p.ref_at
            for c, i in enumerate(free):
                t = self.texts[i]
                d, dr = box_gap(t.box, p.box) / g, box_gap(t.box, rt.box) / g
                if p.kind in ("R", "C", "L") and p.ref[0] == p.kind:
                    if QUANTITY.fullmatch(t.text) and d <= 5:
                        cost[r, c] = d + 0.3 * dr
                    continue
                aligned = abs(t.x - rt.x) < 0.4 * g or abs(t.y - rt.y) < 0.2 * g
                if len(p.pins) >= 3 and t.text.isdigit() and self._edge_distance(t, p.box) < 0.35 * g:
                    continue                                           # a number touching the body edge is a pin number
                if len(p.pins) > 2 and t.text in {q.name for q in p.pins} or p.ref[0] == "D" and t.text in ("K1", "K2", "A1", "A2"):
                    continue                                           # the name of a pin, printed twice
                if FOOTPRINT.fullmatch(t.text) or min(d, dr) > 3 or (not aligned and d > 2.5 and dr > 1.5):
                    continue
                # a text right under the designator is its value even when a pin of a neighbour ends beside it
                # and so is a resistor's 100 printed at its end, over the wire, in the designator's colour
                own = self.wire_color not in (None, t.color) and t.color == rt.color and p.ref[0] in "RCL" \
                    and len(p.pins) == 2 and d < 0.5 and QUANTITY.fullmatch(t.text)
                if self.field_color != t.color and not own:
                    on = self._on_wire(t, tips=not (aligned and dr < 1))
                    # a type is printed right under its chip, where a wire of another part may pass
                    under = len(p.pins) > 7 and d < 2 and len(t.text) > 6 and on and on[0] > 0.8 * g and t.angle == 0 \
                        and p.box[0] < t.center[0] < p.box[2] and re.search(r"[A-Z]\d|\d[A-Z]", t.text)
                    if on and not under:
                        continue
                cost[r, c] = min(d, dr) + (0 if aligned else 2) + 0.2 * min(dr, 6) + (3 if i in likely else 0)
        for r, c in assign(cost):
            if cost[r, c] < 8:
                parts[r].value_at = self.texts[free[c]]
                parts[r].value = parts[r].value_at.text
                self.used.add(free[c])

    def _on_wire(self, t: Text, tips: bool = True) -> tuple[float, P, tuple[P, P]] | None:
        """The wire or pin end a text stands on, as (distance, the point it names, the wire or pin tip)."""
        g = self.g
        best = None
        flat = t.angle % 180 == 0
        ex, ey = t.end
        lo, hi = sorted((t.x, ex) if flat else (t.y, ey))
        points = [(pin.at, pin.at) for b in self.bodies for pin in b.pins] if tips else []
        for a, b in self.wires + points:
            point = a == b
            if not point and (abs(a[1] - b[1]) < 1e-6) != flat:
                continue
            off = (a[1] - t.y) if flat else (a[0] - t.x)        # the line lies under the text as it is read
            if not -0.35 * g < off < 1.1 * g:
                continue
            w0, w1 = sorted((a[0], b[0]) if flat else (a[1], b[1]))
            gap = max(w0 - hi, lo - w1, 0)
            if gap > (0.35 if point else 0.6) * g:
                continue
            d = abs(off) + gap + (0.3 * g if point else 0)
            if best is None or d < best[0]:
                at = min((a, b), key=lambda p: abs((p[0] if flat else p[1]) - (t.x if flat else t.y)))
                best = (d, at, (a, b))
        return best

    def _into_a_body(self, w: tuple[P, P]) -> bool:
        """Whether a line runs into a part's drawing at an end that is no pin's tip: a lead, not a wire. A
        part's drawing read as wires shows by a line ending on another's span with no junction dot."""
        g = self.g
        tips = [pin.at for b in self.bodies for pin in b.pins]
        for end in w:
            if any(math.dist(end, q) < 0.05 * g for q in tips):
                continue
            for b in self.bodies:
                for st in b.art:
                    if any(seg_dist(end, a, c) < 0.1 * g for a, c in zip(st.points, st.points[1:])):
                        return True
            if not any(math.dist(end, d) < 0.3 * g for d in self.dots) and any(
                    o != w and seg_dist(end, *o) < 0.05 * g and min(math.dist(end, q) for q in o) > 0.05 * g
                    for o in self.wires):
                return True
        return False

    def labels(self) -> None:
        bodies = [b.box for b in self.bodies if b.art] + [s.box for s in self.out.graphics if s.closed and not self._sheet(s)]
        for i in self._free(lambda t: (" " not in t.text or self.phrases and re.fullmatch(r"[A-Z\d_+/ -]{3,24}", t.text))
                            and t.color not in self.not_labels
                            and not FOOTPRINT.fullmatch(t.text)
                            and not PART_VALUE.fullmatch(t.text)
                            and not re.fullmatch(r".*:|<.*>", t.text)):              # a title block's TITLE: <TITLE>
            t = self.texts[i]
            hit = self._on_wire(t)
            # Altium names nets by bare numbers on wires; a pin's number on a lead read as a wire is none:
            # taken as a name, it would join every pin 1 on the page (in black only, _drop_pin_numbers looks again)
            if hit and t.text.isdigit() and (self._into_a_body(hit[2]) or self.wire_color is None
                                             and any(box_gap(t.box, box) < 1.5 * self.g for box in bodies)):
                continue
            if hit:
                self.used.add(i)
                self.out.names.append(NetName(t.text, hit[1], "label", t.angle, [], t))

    def _drop_pin_numbers(self) -> None:
        """In black only, most numbers on wires are pins' numbers. One names a net where the wire it is on has no
        other name and reaches one pin at most, and the net goes on at another wire with the same number."""
        out, eps = self.out, 0.02 * self.g
        if self.wire_color is not None or not any(n.name.isdigit() and n.kind == "label" for n in out.names):
            return
        wires = SegIndex(out.wires)
        near = defaultdict(set)                                # wire -> the wires that meet it
        for a, b in out.wires:
            for p in (a, b):
                for w in wires.near(p, eps):
                    if w != (a, b) and seg_dist(p, *w) < eps:
                        near[(a, b)].add(w)
                        near[w].add((a, b))
        for p in self.dots:
            on = [w for w in wires.near(p, eps) if seg_dist(p, *w) < eps]
            for w in on:
                near[w].update(on)
        stands = []
        for n in out.names:
            if not (n.name.isdigit() and n.kind == "label"):
                continue
            todo = [w for w in wires.near(n.at, eps) if seg_dist(n.at, *w) < eps]
            net = set(todo)
            while todo:
                more = near[todo.pop()] - net
                net |= more
                todo += more

            def on_it(p):
                return math.dist(p, n.at) < eps or any(w in net and seg_dist(p, *w) < eps for w in wires.near(p, eps))

            if not any(o is not n and o.name != n.name and on_it(o.at) for o in out.names) \
                    and sum(on_it(q.at) for b in out.parts for q in b.pins) < 2:
                stands.append(n)
        twice = Counter(n.name for n in stands)
        out.names = [n for n in out.names if not (n.name.isdigit() and n.kind == "label")
                     or twice[n.name] > 1 and any(n is s for s in stands)]

    def finish(self) -> None:
        out, g = self.out, self.g
        met = self.dots | {n.at for n in out.names} | {p for p, n in Counter(q.at for b in self.bodies for q in b.pins).items() if n > 1}
        for body in self.bodies:
            own = {q.at for q in body.pins}
            if not body.ref and own and not own & met and not any(q.number or q.name for q in body.pins) \
                    and not any((a in own) != (b in own) for a, b in self.wires):
                out.graphics += body.art                       # an arrow or a mark: nothing names it or leads to it
                sides = [w for w in self.wires if w[0] in own and w[1] in own]
                out.graphics += [Stroke(list(w)) for w in sides]
                self.wires = [w for w in self.wires if w not in sides]
                continue
            plain = [q for q in body.pins if math.dist(q.at, q.inner) < 0.2 * g and not q.number]
            if not body.ref and len(body.pins) > 1 and len(plain) > 0.7 * len(body.pins):
                # wires run straight into it and nothing names it: a bus, or the box of a sheet below this one,
                # whose entries carry the names of the nets they pass on
                out.names += [NetName(q.name, q.at, "label") for q in body.pins if q.name]
            elif body.pins and (body.ref or len(body.pins) > 1):
                out.parts.append(body)
                continue
            out.graphics += body.art
        out.wires = sorted({tuple(sorted(w)) for w in self.wires if math.dist(*w) > 0.1 * g})
        self._drop_pin_numbers()
        for pin in (p for b in out.parts for p in b.pins):     # a wire passes over the pin's end, with no dot: KiCad
            if pin.at in self.dots or not any(seg_dist(pin.at, *w) < 0.02 * g and pin.at not in w for w in out.wires):
                continue                                       # would join them, so the pin takes in its own wire's start
            on = [w for w in out.wires if pin.at in w]
            if len(on) == 1:
                far = on[0][1] if on[0][0] == pin.at else on[0][0]
                if seg_dist(pin.at, pin.inner, far) < 0.15 * g and math.dist(pin.at, pin.inner) > 0.2 * g:
                    pin.at = far
                    out.wires.remove(on[0])
        pins = [pin.at for b in out.parts for pin in b.pins]
        if self.frames:                                        # the ticks between a frame's borders are no wires
            inner = min(self.frames, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
            out.wires = [w for w in out.wires if inside(w[0], inner, -0.1 * g) and inside(w[1], inner, -0.1 * g)]
        out.wires = _through_crossings(out.wires, self.dots, set(pins) | {n.at for n in out.names}, g)
        ends = Counter(p for w in out.wires for p in w)
        ends.update(pins)
        ends.update(n.at for n in out.names if n.kind != "label")
        nc = re.compile(r"(?i)N\.?/?C\.?|DNC|NIC")
        for b in out.parts:                                    # "not connected" as the symbol says, and so drawn
            for pin in b.pins:
                if nc.fullmatch(pin.name) and ends[pin.at] == 1 and pin.at not in self.dots \
                        and not any(n.at == pin.at for n in out.names) \
                        and not any(seg_dist(pin.at, *w) < 0.02 * g for w in out.wires):
                    pin.kind = "no_connect"
        wire_index = SegIndex(out.wires)
        for p in self.dots | set(ends):
            through = sum(1 for a, b in wire_index.near(p, 0.02 * g)
                          if p not in (a, b) and seg_dist(p, a, b) < 0.02 * g)
            if (p in self.dots and through + ends[p] > 1) or (through and ends[p]) or ends[p] > 2:
                out.junctions.append(p)
        for b in out.parts:
            if not any(p.number for p in b.pins):
                b.numbered = False
                cathode = self._cathode(b)
                if cathode is not None:                        # KiCad's diodes and LEDs: 1 is K, 2 is A
                    b.pins.sort(key=lambda p: p is not cathode)
                else:
                    b.pins.sort(key=lambda p: (round(p.at[0] + p.at[1], 3), p.at))
                for k, pin in enumerate(b.pins, 1):
                    pin.number = str(k)
                if cathode is not None:
                    out.warnings.append({"kind": "pins_numbered_by_the_diode_symbol", "part": b.ref,
                                         "numbers": "1 cathode, 2 anode"})
                elif b.kind not in ("R", "C", "L") and len(b.pins) > 1:
                    out.warnings.append({"kind": "pins_not_numbered_on_the_page", "part": b.ref, "pins": len(b.pins)})
            doubt = sorted({p.number for p in b.pins if [q.number for q in b.pins].count(p.number) > 1 or not p.number})
            if doubt:
                out.warnings.append({"kind": "pin_numbers_unclear", "part": b.ref, "numbers": doubt})
                seen, k = set(), 1
                for pin in b.pins:
                    if not pin.number or pin.number in seen:
                        pin.number, pin.invented, k = f"X{k}", True, k + 1
                    seen.add(pin.number)
            if not b.ref:
                out.warnings.append({"kind": "no_designator", "at_mm": [round(v, 1) for v in b.box], "pins": len(b.pins)})
        out.notes = [self.texts[i] for i in self._free()]
        if self.frames:                                        # the frame's own marks: KiCad draws its own
            inner = min(self.frames, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
            out.notes = [t for t in out.notes if inside(t.center, inner, -0.2 * g)]
            out.graphics = [s for s in out.graphics if inside(s.box[:2], inner, -0.2 * g) and inside(s.box[2:], inner, -0.2 * g)]


# --- connectivity ---------------------------------------------------------------------


def netlist(circuits: list[Circuit], refs: dict[int, str], shared: set[str] | None = None) -> dict[str, set[tuple[str, str]]]:
    """The nets as drawn, from the page geometry alone: name -> {(designator, pin)}.

    `refs` gives each part's final designator by id(). A name in `shared` (all
    names when it is None), a supply or a port is one net on every page; any
    other name joins only on its own page.
    """
    up: dict = {}

    def find(a):
        up.setdefault(a, a)
        while up[a] != a:
            up[a] = up[up[a]]
            a = up[a]
        return a

    def join(a, b):
        up[find(a)] = find(b)

    pins, names = [], set()
    for k, c in enumerate(circuits):
        def node(p, k=k, g=c.grid, o=c.origin):
            return k, round((p[0] - o[0]) / g), round((p[1] - o[1]) / g)

        points = {pin.at for b in c.parts for pin in b.pins} | {n.at for n in c.names} | set(c.junctions)
        points |= {p for w in c.wires for p in w}
        for a, b in c.wires:
            for p in points:
                if seg_dist(p, a, b) < 0.02 * c.grid and (p in (a, b) or p in c.junctions
                                                          or any(n.at == p for n in c.names)):
                    join(node(p), node(a))
        # KiCad joins local labels to an identically named supply/port on this sheet.
        global_here = {n.name for n in c.names if shared is None or n.name in shared or n.kind != "label"}
        for n in c.names:
            across = shared is None or n.name in shared or n.kind != "label"
            key = ("name", n.name) if across else ("name", n.name, k)
            if not across and n.name in global_here:
                join(key, ("name", n.name))
            join(node(n.at), key)
            names.add(key)
        pins += [(node(pin.at), (refs[id(b)], pin.number)) for b in c.parts for pin in b.pins]
    label = defaultdict(set)
    for key in names:
        label[find(key)].add(key[1])
    groups = defaultdict(set)
    for n, pin in pins:
        groups[find(n)].add(pin)
    titles = {root: "/".join(sorted(label[root])) or f"net@{root}" for root in groups}
    # Equal local names on separate sheets must not collapse into one dictionary entry.
    counts = Counter(titles.values())
    return {title if counts[title] == 1 else f"{title}@{root}": groups[root]
            for root, title in titles.items()}


def _through_crossings(wires, dots, keep, g) -> list:
    """Two straight wires crossing with no dot are two nets. Printed in pieces, their pieces end at the
    crossing, four ends at one point, which reads as a junction and which KiCad would join: each wire's
    two pieces there are made one, through the crossing. A dot, a pin or a name at the point keeps it. So
    are the two pieces of one that crosses another printed whole."""
    tol = 0.02 * g
    live = dict(enumerate(tuple(w) for w in wires))
    at = defaultdict(set)
    for k, (a, b) in live.items():
        at[a].add(k)
        at[b].add(k)
    nxt = len(live)
    whole = SegIndex([tuple(w) for w in wires])
    for p in list(at):
        ks = at[p]
        if len(ks) == 2 and p not in dots and p not in keep:
            q1, q2 = (live[k][live[k][0] == p] for k in ks)
            if seg_dist(p, q1, q2) < tol and min(math.dist(p, q1), math.dist(p, q2)) > tol and any(
                    p not in (a, b) and seg_dist(p, a, b) < tol and seg_dist(q1, a, b) > tol < seg_dist(q2, a, b)
                    for a, b in whole.near(p, tol)):
                for k in list(ks):
                    for e in live.pop(k):
                        at[e].discard(k)
                live[nxt] = (q1, q2)
                at[q1].add(nxt)
                at[q2].add(nxt)
                nxt += 1
            continue
        if len(ks) != 4 or p in dots or p in keep:
            continue
        side = {}
        for k in ks:
            a, b = live[k]
            q = b if a == p else a
            dx, dy = q[0] - p[0], q[1] - p[1]
            d = ("r" if dx > 0 else "l") if abs(dy) <= tol and abs(dx) > tol else \
                ("d" if dy > 0 else "u") if abs(dx) <= tol and abs(dy) > tol else None
            if d is None or d in side:
                break
            side[d] = (k, q)
        else:
            if set(side) != {"l", "r", "u", "d"}:
                continue
            for one, two in (("l", "r"), ("u", "d")):
                (k1, q1), (k2, q2) = side[one], side[two]
                for k in (k1, k2):
                    for e in live.pop(k):
                        at[e].discard(k)
                live[nxt] = (q1, q2)
                at[q1].add(nxt)
                at[q2].add(nxt)
                nxt += 1
    return sorted({tuple(sorted(w)) for w in live.values()})
