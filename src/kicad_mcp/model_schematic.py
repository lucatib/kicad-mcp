"""A KiCad project from the board model, with what is only guessed marked as such.

Parts are boxes with the pins known so far, joined by net labels. The measured
pins of a net carry a plain label, or a power symbol where the net is a supply
or ground. A net that a guess helped to make has a name
ending in "?", and the pins only a guess puts on it carry it in colour. A part
without a confirmed number shows a Verify field.
"""
from __future__ import annotations

import math
import re
from pathlib import Path

from . import board_model
from .errors import ToolInputError
from .image.reading import FIELD, G, _kind
from .pdf.project import out_dir, write_project
from .pdf.reader import Page, Stroke, Text
from .pdf.recognise import Circuit, NetName, Part, Pin
from .rails import rail

GUESS = (204, 102, 0)         # the colour of whatever is not confirmed
CHAR = 0.95                   # width of a character, grid steps (one step is 1.27 mm in KiCad)
PITCH = 2                     # between pins, grid steps
GAP = 3                       # between parts, grid steps
PAD = 3                       # between a function's frame and its parts
TITLE = 4                     # room for the frame's title
LEGEND = 6                    # room for the note at the top of the sheet
FLAGS = 10                    # room for the row of supplies and their flags under it
SYMBOL = 3                    # a power symbol and the gap to its name, grid steps
OTHER = "Other parts"
REF = re.compile(r"[A-Za-z_]+\d+[A-Z]?")
NOTE = ('Drawn from a board model. In this colour: connections guessed from photos (net names ending in "?") '
        "and parts to verify. Measure them, update the model and generate again.")


# --- nets ----------------------------------------------------------------------------


def _natural(text: str) -> list:
    return [(0, int(t), "") if t.isdigit() else (1, 0, t) for t in re.findall(r"\d+|\D+", text)]


def plan(model: dict) -> dict:
    """The nets to draw: measured islands, joined by the guesses that contradict nothing.

    A guess that would join two different net names is left out (`not_drawn`),
    and islands that share only a net name are joined as a guess.
    """
    names = {f"{p['ref']}.{p['pin']}": p["net"] for p in model.get("pins", []) if p.get("net")}
    islands = board_model._groups(model, confirmed_only=True)
    of = {pin: i for i, pins in enumerate(islands) for pin in pins}
    parent = list(range(len(islands)))
    called = [{names[p] for p in pins if p in names} for pins in islands]

    def find(i: int) -> int:
        while parent[i] != i:
            i = parent[i]
        return i

    def join(i: int, j: int) -> None:
        i, j = find(i), find(j)
        if i != j:
            parent[j] = i
            called[i] |= called[j]

    not_drawn = []
    guesses = [c for c in model.get("connections", []) if c["status"] == "hypothesis"]
    for c in sorted(guesses, key=lambda c: -(c.get("confidence") or 0)):
        a, b = find(of[c["a"]]), find(of[c["b"]])
        if len(called[a] | called[b]) > 1:
            not_drawn.append({**c, "why": "it would join " + " and ".join(sorted(called[a] | called[b]))})
        else:
            join(a, b)

    by_name_only = []
    for net in sorted(set(names.values())):
        roots = sorted({find(i) for i in range(len(islands)) if net in called[find(i)]},
                       key=lambda r: (-sum(len(islands[i]) for i in range(len(islands)) if find(i) == r), r))
        for other in roots[1:]:
            by_name_only.append({"net": net, "pins": sorted(p for i, pins in enumerate(islands) if find(i) == other
                                                            for p in pins)})
            join(roots[0], other)

    nets, used = [], set(names.values())
    for root in sorted({find(i) for i in range(len(islands))}):
        members = [pins for i, pins in enumerate(islands) if find(i) == root]
        pins = sorted(p for m in members for p in m)
        if len(pins) < 2 and not called[root]:
            continue
        # the largest measured piece is the net; what guesses add to it is marked
        measured = max((m for m in members if len(m) > 1), key=len, default=[])
        guessed = [p for p in pins if p not in measured] if len(members) > 1 else []
        name = next(iter(called[root]), None)
        if name is None:
            name = base = "NET_" + re.sub(r"\W", "_", min(pins, key=_natural))
            k = 1
            while name in used or name + "?" in used:
                k += 1
                name = f"{base}_{k}"
        name += "?" if guessed else ""
        used.add(name)
        nets.append({"name": name, "pins": pins, "guessed": guessed})
    return {"nets": nets, "not_drawn": not_drawn, "joined_by_name_only": by_name_only}


# --- parts ---------------------------------------------------------------------------


def _identity(part: dict) -> tuple[str, str | None]:
    """(value, what to verify): the best that is known of the part, with a ? until its number is confirmed."""
    if part.get("confirmed_mpn"):
        return part["confirmed_mpn"], None
    best = max(part.get("candidates") or [], key=lambda c: c.get("confidence") or 0, default=None)
    marking = (part.get("marking_raw") or "").strip()
    if best:
        sure = f" {round(best['confidence'] * 100)}%" if best.get("confidence") is not None else ""
        read = f', marked "{marking}"' if marking else ""
        return best["mpn"] + "?", f"Verify: {best['mpn']}{sure}{read}"
    if marking:
        return marking + "?", f'Verify: marked "{marking}"'
    return ((part.get("package") or "").strip() or part["ref"]) + "?", "Verify: part unknown"


def _text(text: str, x: float, y: float, paint=None, size: float = 1.0) -> Text:
    return Text(text, x * G, y * G, 0, FIELD * size, len(text) * CHAR * size * G, paint=paint)


def _supply(name: str, x: float, y: float, way: tuple[int, int], paint=None) -> NetName:
    """A power symbol with its pin at (x, y), drawn along `way` as KiCad's: an arrow for a supply, a triangle for ground."""
    dx, dy = way

    def at(along: float, across: float) -> tuple[float, float]:
        return (x + dx * along - dy * across) * G, (y + dy * along + dx * across) * G

    if rail(name) == "down":
        art = [Stroke([at(0, 0), at(1, 0), at(1, 1), at(2, 0), at(1, -1), at(1, 0)], 0.15)]
    else:
        art = [Stroke([at(0, 0), at(2, 0)], 0.15), Stroke([at(1, -0.6), at(2, 0), at(1, 0.6)], 0.15)]
    long = len(name) * CHAR
    if dx:
        text = _text(name, x + SYMBOL - 0.5 if dx > 0 else x - SYMBOL + 0.5 - long, y + 0.4, paint)
    else:
        text = _text(name, x - long / 2, y + (3.4 if dy > 0 else -2.5), paint)
    return NetName(name, (x * G, y * G), "power", art=art, text=text)


def _supply_row(names: list[str], y: int) -> list[NetName]:
    """Each supply once more on its own, where its PWR_FLAG goes: KiCad's rule check wants to know it is fed."""
    out, x = [], 0
    for name in names:
        room = max(10, math.ceil(len(name) * CHAR)) + 2  # the flag's own name is that long
        out.append(_supply(name, x + room // 2, y, (0, 1 if rail(name) == "down" else -1)))
        x += room
    return out


class _Cell:
    """A part and the room it takes, in grid steps from its own corner."""

    def __init__(self, spec: dict, pins: list[dict], label_of: dict[str, tuple[str, bool]]):
        self.ref, self.spec = spec["ref"], spec
        pins = sorted(pins, key=lambda p: _natural(p["pin"]))
        half = (len(pins) + 1) // 2
        self.sides = [pins[:half], pins[half:]]
        self.labels = label_of
        self.value, self.verify = _identity(spec)
        self.lead = max([2, *(math.ceil(len(p["pin"]) * CHAR) + 1 for p in pins)])

        def width(texts) -> int:
            return max((math.ceil(len(t) * CHAR) for t in texts), default=0)

        def reach(net: str) -> int:
            return math.ceil(len(net) * CHAR) + (SYMBOL if rail(net) else 0)
        inner = [width(p.get("name") or "" for p in side) for side in self.sides]
        self.box_w = max(6, sum(inner) + 4)
        outer = [max((reach(label_of[k][0]) for p in side if (k := f"{self.ref}.{p['pin']}") in label_of), default=0)
                 for side in self.sides]
        self.left = (outer[0] + 1 if outer[0] else 0) + (self.lead if self.sides[0] else 0)
        right = (outer[1] + 1 if outer[1] else 0) + (self.lead if self.sides[1] else 0)
        texts = width([self.ref, self.value, self.verify or ""])
        self.w = self.left + max(self.box_w + right, texts) + 1
        self.box_h = PITCH * max(half, 1) + PITCH
        self.h = 2 + self.box_h + (4 if self.verify else 2) + 1

    def draw(self, x0: int, y0: int, names: list[NetName], no_connects: list) -> Part:
        x, y, w, h = x0 + self.left, y0 + 2, self.box_w, self.box_h
        outline = Stroke([(x * G, y * G), ((x + w) * G, y * G), ((x + w) * G, (y + h) * G), (x * G, (y + h) * G),
                          (x * G, y * G)], 0.15)
        part = Part([outline], ref=self.ref, value=self.value, kind=_kind(self.ref),
                    ref_at=_text(self.ref, x, y - 0.5), value_at=_text(self.value, x, y + h + 1.5))
        verify = _text(self.verify, x, y + h + 3.5, GUESS) if self.verify else None
        part.fields = [("Verify", self.verify, verify)] if self.verify else []
        for field, key in (("Package", "package"), ("Marking", "marking_raw"), ("MPN", "confirmed_mpn")):
            if self.spec.get(key):
                part.fields.append((field, self.spec[key], None))
        for side, pins in zip((-1, 1), self.sides):
            edge = x if side < 0 else x + w
            for k, pin in enumerate(pins, 1):
                row = (y + k * PITCH) * G
                at = ((edge + side * self.lead) * G, row)
                part.pins.append(Pin(at=at, inner=(edge * G, row), number=pin["pin"], name=pin.get("name") or ""))
                net = self.labels.get(f"{self.ref}.{pin['pin']}")
                if net and rail(net[0]):
                    names.append(_supply(net[0], edge + side * self.lead, y + k * PITCH, (side, 0),
                                         GUESS if net[1] else None))
                elif net:
                    text = _text(net[0], 0, 0, GUESS if net[1] else None)
                    names.append(NetName(net[0], at, "label", angle=180 if side < 0 else 0, text=text))
                elif pin.get("no_connect"):
                    no_connects.append(at)
        return part


def _pack(sizes: list[tuple[int, int]], gap: int) -> tuple[list[tuple[int, int]], int, int]:
    """Rows of boxes in the order given, about as wide as an A-size sheet: corners, then the whole's size."""
    area = sum((w + gap) * (h + gap) for w, h in sizes)
    limit = max([math.ceil(math.sqrt(area * 1.5)), *(w for w, _ in sizes)])
    at, x, y, row, right = [], 0, 0, 0, 0
    for w, h in sizes:
        if x and x + w > limit:
            x, y, row = 0, y + row + gap, 0
        at.append((x, y))
        right, row = max(right, x + w), max(row, h)
        x += w + gap
    return at, right, y + row


def to_circuit(model: dict, planned: dict, group_by_function: bool = True) -> Circuit:
    labels = {p: (n["name"], p in n["guessed"]) for n in planned["nets"] for p in n["pins"]}
    pins: dict[str, list[dict]] = {}
    for p in model.get("pins", []):
        pins.setdefault(p["ref"], []).append(p)
    blocks: dict[str, list[_Cell]] = {}
    for spec in model["parts"]:
        function = ((spec.get("function") or "").strip() or OTHER) if group_by_function else ""
        blocks.setdefault(function, []).append(_Cell(spec, pins.get(spec["ref"], []), labels))
    if OTHER in blocks:
        blocks[OTHER] = blocks.pop(OTHER)  # last
    pad, title = (PAD, TITLE) if group_by_function else (0, 0)

    inner = {f: _pack([(c.w, c.h) for c in cells], GAP) for f, cells in blocks.items()}
    sizes = [(max(w, math.ceil(len(f) * CHAR * 2)) + 2 * pad, h + 2 * pad + title) for f, (_, w, h) in inner.items()]
    corners, width, height = _pack(sizes, GAP)
    out = Circuit(Page(1, 0, 0), G)
    supplies = sorted({n["name"] for n in planned["nets"] if rail(n["name"])}, key=_natural)
    out.names += _supply_row(supplies, LEGEND + 4)
    top = LEGEND + (FLAGS if supplies else 0)
    if supplies:
        width = max(width, math.ceil(max(t.x + t.length for n in out.names if (t := n.text)) / G) + 5)
    for (function, cells), (bx, by), (w, h) in zip(blocks.items(), corners, sizes):
        by += top
        if group_by_function:
            out.graphics.append(Stroke([(bx * G, by * G), ((bx + w) * G, by * G), ((bx + w) * G, (by + h) * G),
                                        (bx * G, (by + h) * G), (bx * G, by * G)], 0.15))
            out.notes.append(_text(function, bx + 1, by + 3, size=2))
        for cell, (x, y) in zip(cells, inner[function][0]):
            out.parts.append(cell.draw(bx + pad + x, by + pad + title + y, out.names, out.no_connects))
            if not any(cell.sides):
                out.warnings.append({"kind": "no_pins", "ref": cell.ref})
    note = _text(NOTE, 0, 2, GUESS)
    out.notes.append(note)
    out.page = Page(1, max(width * G, note.length), (height + top) * G)
    return out


# --- the project ---------------------------------------------------------------------


def generate(install, path: str, output_dir: str | None = None, project_name: str | None = None,
             group_by_function: bool = True, overwrite: bool = False) -> dict:
    with board_model._LOCK:
        source, model = board_model._open(path)
    errors, warnings = board_model.problems(model)
    if errors:
        raise ToolInputError("The model has errors: " + "; ".join(f"{e['where']}: {e['message']}" for e in errors[:5]),
                             remedy="Correct them with update_board_model; check_board_model lists them all.")
    if not model["parts"]:
        raise ToolInputError("The model has no parts to draw.", remedy="Add them with update_board_model.")
    odd = [p["ref"] for p in model["parts"] if not REF.fullmatch(p["ref"])]
    if odd:
        raise ToolInputError(f"KiCad needs designators like U1 or J2, not {', '.join(odd[:5])}.",
                             remedy="Rename these parts in the model.")
    name, out = out_dir(source, output_dir, project_name, overwrite)
    planned = plan(model)
    circuit = to_circuit(model, planned, group_by_function)
    drawn = {p for n in planned["nets"] for p in n["pins"]}
    extra = {
        "unconfirmed_connections": sorted((c for c in model["connections"] if c["status"] == "hypothesis"),
                                          key=lambda c: c.get("confidence") or 0),
        "unconfirmed_parts": [p["ref"] for p in model["parts"] if not p.get("confirmed_mpn")],
        "not_drawn": planned["not_drawn"],
        "joined_by_name_only": planned["joined_by_name_only"],
        "unmeasured_pins": [k for p in model["pins"] if (k := f"{p['ref']}.{p['pin']}") not in drawn
                            and not p.get("no_connect")],
        "model_warnings": warnings,
        "limits": [
            "Only the parts, pins and connections in the model are drawn: a pin nobody recorded is missing.",
            'A net name ending in "?" holds at least one guess; its guessed pins have a coloured label.',
            "Supplies and grounds are power symbols; a PWR_FLAG on each only tells KiCad that the board feeds it.",
            "Symbols are plain boxes and no footprints are assigned.",
        ],
    }
    base = {r: re.sub(r"(?<=\d)[A-Z]$", "", r) if re.fullmatch(r"[A-Z]+\d+[A-Z]", r) else r
            for r in (p["ref"] for p in model["parts"])}
    expected = {n["name"]: {(base[ref], pin) for ref, pin in map(board_model._split, n["pins"])}
                for n in planned["nets"]}
    return write_project(install, [circuit], source=source, out=out, name=name, net_scope="global",
                         overwrite=overwrite, skipped=[], extra=extra, expected=expected,
                         report_name="board_report.json", origin="a board model",
                         check_note="KiCad's netlist of the written files against the model's nets, guesses included.")
