"""A page read by the AI client, as JSON, turned into the circuit the writer takes.

When a picture cannot be traced (a photo, a hand drawing, a poor scan), the
tool returns the page image and SCHEMA; the client reads the circuit and calls
again with it. There is no drawing to follow, so each part becomes a box with
its pins on both sides, laid out in reading order, and every pin carries a
label (or a supply symbol) naming its net: KiCad joins pins by those names.
"""

from __future__ import annotations

import json
import math
import re

from ..errors import ToolInputError
from ..pdf.reader import Page, Stroke, Text
from ..pdf.recognise import GROUND, Circuit, NetName, Part, Pin

G = 2.54                      # the layout grid, mm: one KiCad step once written
BOX_W = 4                     # box width, grid steps
LEAD = 2                      # pin length, grid steps
COL = 16                      # from one column of parts to the next, grid steps (room for labels)
ROW_GAP = 6                   # between rows, grid steps
FIELD = 1.27 / (0.5 * 0.72)   # a Text size that pdf.to_kicad.Frame.size writes as KiCad's 1.27 mm
SUPPLY = re.compile(r"(?i)^([+-]?\d+(\.\d+)?V\d*|V(CC|DD|EE|SS|BAT|IN|BUS)\w*)$")
PREFIX = re.compile(r"[A-Z]+")

SCHEMA = {
    "pages": [{
        "page": "page number, from 1",
        "parts": [{
            "ref": "designator as printed, e.g. R1, U3A",
            "value": "value or part number as printed, or empty",
            "pins": [{"number": "pin number as printed (guess 1, 2, ... in order if none is)",
                      "name": "pin name if printed, else empty",
                      "net": "the net the pin is on: its label or supply name, or any name shared "
                             "by every pin wired to it (N1, N2, ...)"}],
        }],
    }],
}


def parse(circuit: dict | str) -> dict[int, list[dict]]:
    """The reading by page number, checked: every part has a designator, every pin a number and a net."""
    if isinstance(circuit, str):
        try:
            circuit = json.loads(circuit)
        except json.JSONDecodeError as exc:
            raise ToolInputError(f"circuit is not valid JSON: {exc}") from exc
    if not isinstance(circuit, dict) or not isinstance(circuit.get("pages"), list):
        raise ToolInputError("circuit needs a 'pages' list.", remedy=f"Follow this shape: {json.dumps(SCHEMA)}")
    out: dict[int, list[dict]] = {}
    for k, page in enumerate(circuit["pages"], 1):
        if not isinstance(page, dict):
            raise ToolInputError(f"circuit page {k} is not an object.")
        number = page.get("page", k)
        if not isinstance(number, int) or number < 1:
            raise ToolInputError(f"circuit page {k}: 'page' must be a page number from 1, not {number!r}.")
        parts = []
        for j, part in enumerate(page.get("parts") or [], 1):
            ref = part.get("ref") if isinstance(part, dict) else None
            if not isinstance(ref, str) or not ref.strip():
                raise ToolInputError(f"circuit page {number}, part {j}: needs a 'ref' (designator).")
            pins = []
            for q, pin in enumerate(part.get("pins") or [], 1):
                if not isinstance(pin, dict) or str(pin.get("number", "")).strip() == "":
                    raise ToolInputError(f"circuit page {number}, part {ref}, pin {q}: needs a 'number'.")
                net = pin.get("net")
                if not isinstance(net, str) or not net.strip():
                    raise ToolInputError(f"circuit page {number}, part {ref}, pin {pin.get('number')}: needs a 'net'.")
                pins.append({"number": str(pin["number"]).strip(), "name": str(pin.get("name") or "").strip(),
                             "net": net.strip()})
            parts.append({"ref": ref.strip(), "value": str(part.get("value") or "").strip(), "pins": pins})
        out[number] = out.get(number, []) + parts
    return out


def is_supply(net: str) -> bool:
    return bool(GROUND.search(net) or SUPPLY.match(net))


def to_circuit(number: int, parts: list[dict]) -> Circuit:
    """Boxes in reading order, a column of them after another, each pin labelled with its net."""
    cols = max(1, math.ceil(math.sqrt(len(parts))))
    placed: list[Part] = []
    names: list[NetName] = []
    warnings: list[dict] = []
    x0, y0, row_h, right, bottom = 8, 8, 0, 0, 0
    for k, spec in enumerate(parts):
        if k and k % cols == 0:
            x0, y0, row_h = 8, y0 + row_h + ROW_GAP, 0
        pins = spec["pins"]
        left_n = (len(pins) + 1) // 2
        left, right_side = pins[:left_n], pins[left_n:]
        h = max(len(left), len(right_side), 1) + 1
        box = Stroke([(x0 * G, y0 * G), ((x0 + BOX_W) * G, y0 * G), ((x0 + BOX_W) * G, (y0 + h) * G),
                      (x0 * G, (y0 + h) * G), (x0 * G, y0 * G)], 0.15)
        part = Part([box], ref=spec["ref"], value=spec["value"], kind=_kind(spec["ref"]),
                    ref_at=Text(spec["ref"], x0 * G, (y0 - 0.5) * G, 0, FIELD, len(spec["ref"]) * FIELD * 0.6),
                    value_at=Text(spec["value"], x0 * G, (y0 + h + 1.5) * G, 0, FIELD,
                                  len(spec["value"]) * FIELD * 0.6) if spec["value"] else None)
        for side, group in ((-1, left), (1, right_side)):
            edge = x0 if side < 0 else x0 + BOX_W
            for r, pin in enumerate(group, 1):
                at = ((edge + side * LEAD) * G, (y0 + r) * G)
                part.pins.append(Pin(at=at, inner=(edge * G, (y0 + r) * G), number=pin["number"], name=pin["name"]))
                kind = "power" if is_supply(pin["net"]) else "label"
                names.append(NetName(pin["net"], at, kind, angle=180 if side < 0 else 0))
        if not pins:
            warnings.append({"kind": "no_pins", "ref": spec["ref"]})
        placed.append(part)
        right, bottom = max(right, x0 + BOX_W + LEAD + 10), max(bottom, y0 + h + 4)
        row_h = max(row_h, h + 2)
        x0 += COL
    page = Page(number, max(right, 40) * G, max(bottom, 30) * G)
    return Circuit(page, G, parts=placed, names=names, warnings=warnings, origin=(0.0, 0.0))


def expected_nets(pages: dict[int, list[dict]], net_scope: str = "global") -> dict[str, set[tuple[str, str]]]:
    """Net name -> {(designator, pin number)}, straight from the reading: what the project must connect.

    With net_scope 'page' a plain name joins only on its page; supplies join everywhere.
    """
    nets: dict[str, set[tuple[str, str]]] = {}
    for number, parts in pages.items():
        for part in parts:
            for pin in part["pins"]:
                key = pin["net"] if net_scope == "global" or is_supply(pin["net"]) else f"{pin['net']}@{number}"
                nets.setdefault(key, set()).add((part["ref"], pin["number"]))
    return nets


def _kind(ref: str) -> str:
    m = PREFIX.match(ref)
    prefix = m.group() if m else ""
    return prefix if prefix in ("R", "C", "L") else "box"
