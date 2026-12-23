"""import_multisim: an NI Multisim design (.ms11 to .ms14) to a KiCad project, checked against Multisim's own nodes.

The file is XML, imploded in blocks. Each sheet holds its drawing (symbols, pins, links) and, apart from it, the
circuit the simulator runs: components, their ports, and the node every port is on. KiCad's netlist of the written
project is compared with those nodes. Multisim 10 and earlier keep the sheet as serialised program objects instead.
"""

from __future__ import annotations

import math
import re
import struct
import xml.etree.ElementTree as ET
from collections import defaultdict
from pathlib import Path

from ..errors import ToolInputError
from ..pdf import netnames, target
from ..pdf.project import out_dir, place
from ..pdf.reader import Page, Stroke, Text
from ..pdf.recognise import GROUND, Circuit, NetName, Part, Pin
from .explode import explode

MAGIC = b"MSMCompressedElectronicsWorkbenchXML"
GRIDS = (9.0, 4.5, 3.0, 1.5, 1.0)          # drawing units; symbols are laid on 9
MAX_SIZE = 200_000_000
P = tuple[float, float]


def convert(install, source: str | Path, output_dir: str | Path | None = None, project_name: str | None = None,
            overwrite: bool = False, mode: str = "auto", project: str | None = None) -> dict:
    src = Path(source).expanduser()
    if not src.is_file() or not re.fullmatch(r"\.ms\d+", src.suffix.lower()):
        raise ToolInputError(f"No Multisim design at {src}.", remedy="Pass the path of a .ms11 (to .ms14) file.")
    target.check(mode, project)
    if mode == "new":
        out_dir(src, output_dir, project_name, overwrite)
    circuits, expected = to_circuits(_tree(src))
    return place(install, circuits, source=src, mode=mode, project=project, output_dir=output_dir,
                 project_name=project_name, overwrite=overwrite, net_scope="page", skipped=[], expected=expected,
                 extra={"limits": ["Simulation models, analyses and instrument settings are not converted: a source or an "
                                   "instrument becomes a plain symbol.",
                                   "Footprints are not converted; assign them in KiCad."]},
                 origin="a Multisim design",
                 check_note="KiCad's netlist of the written files against the nodes stored in the Multisim file.")


def unpack(data: bytes) -> bytes:
    """The XML of a .ms file: the magic word, the full size, then blocks (their two sizes, the imploded bytes)."""
    if not data.startswith(MAGIC):
        raise ToolInputError("Not a Multisim file.", remedy="Pass a .ms11 (to .ms14) file saved by Multisim.")
    at = len(MAGIC)
    total = struct.unpack_from("<Q", data, at)[0]
    if total > MAX_SIZE:
        raise ToolInputError(f"The file says it holds {total} bytes: it is damaged or not a schematic.")
    at += 8
    out = bytearray()
    try:
        while len(out) < total:
            size, packed = struct.unpack_from("<II", data, at)
            block, end = explode(data, at + 8)
            if len(block) != size or end > at + 8 + packed:
                raise ValueError("a block's size is not the one stated")
            out += block
            at += 8 + packed
    except (ValueError, struct.error) as exc:
        raise ToolInputError(f"The Multisim file cannot be unpacked: {exc}.") from exc
    return bytes(out)


def _tree(src: Path) -> ET.Element:
    text = unpack(src.read_bytes()).decode("cp1252", "replace")
    if "<!DOCTYPE" in text or "<!ENTITY" in text:
        raise ToolInputError("The Multisim file declares XML entities, which Multisim never writes: not read.")
    try:
        root = ET.fromstring(re.sub(r"^\s*<\?xml[^>]*\?>", "", text))
    except ET.ParseError as exc:
        raise ToolInputError(f"The Multisim file's XML is damaged: {exc}.") from exc
    if root.find(".//CIITHierDoc") is None:
        raise ToolInputError(f"{src.name} was saved by Multisim 10 or earlier, which keeps the sheet as program objects "
                             "this reader does not know.",
                             remedy="Open it in Multisim 11 or later and save it, or print it to PDF and use import_pdf.")
    return root


def text_of(value: str | None) -> str:
    """'&ASCR1' is R1; '&UNI330k_uc103a9' is 330k and one UTF-16 unit, 03a9."""
    value = value or ""
    if value.startswith("&ASC"):
        return value[4:]
    if not value.startswith("&UNI"):
        return value
    out, at = "", 4
    while at < len(value):
        m = re.compile(r"_uc(\d)").match(value, at)
        if m and re.fullmatch(r"[0-9a-fA-F]+", digits := value[m.end():m.end() + 4 * int(m[1])]) \
                and len(digits) == 4 * int(m[1]):
            out += "".join(chr(int(digits[k:k + 4], 16)) for k in range(0, len(digits), 4))
            at = m.end() + len(digits)
        else:
            out += value[at]
            at += 1
    return out


class _Turn:
    """An object's matrix, and that of the symbol it belongs to: from its own coordinates to the sheet's."""

    def __init__(self, e: ET.Element, outer: "_Turn | None" = None):
        self.outer = outer
        self.m = [float(e.get(f"Transformer-M{k}", d)) for k, d in
                  (("00", 1), ("01", 0), ("10", 0), ("11", 1), ("20", 0), ("21", 0))]

    def __call__(self, x: float, y: float) -> P:
        a, b, c, d, tx, ty = self.m
        x, y = a * x + c * y + tx, b * x + d * y + ty
        return self.outer(x, y) if self.outer else (round(x, 2), round(y, 2))


def _xy(e: ET.Element, x: str, y: str) -> P:
    return float(e.get(x, 0)), float(e.get(y, 0))


def to_circuits(root: ET.Element) -> tuple[list[Circuit], dict[str, set[tuple[str, str]]]]:
    expected: dict[str, set[tuple[str, str]]] = {}
    circuits = []
    for number, doc in enumerate(root.iter("CIITHierDoc"), 1):
        c, nets = _sheet(doc, number)
        if c.parts:
            circuits.append(c)
            expected.update(nets)
    if not circuits:
        raise ToolInputError("The Multisim file holds no components.")
    if len(circuits) > 1:
        circuits[0].warnings.append({"kind": "several_sheets", "sheets": len(circuits),
                                     "note": "Each sheet is converted on its own: nets that pass from one to another "
                                             "through connectors must be joined by hand."})
    return circuits, expected


def _sheet(doc: ET.Element, number: int) -> tuple[Circuit, dict[str, set[tuple[str, str]]]]:
    by_id = {i.get("CiID"): i[0] for i in doc.iter("Item") if i.get("CiID") and len(i)}
    nodes = {k: text_of(e.get("LocalName")) for k, e in by_id.items() if e.tag == "CiNode"}
    node_of = {k: n.get("CiID") for k, e in by_id.items() if e.tag == "CiPort"
               for n in e.findall("Nodes/Item") if n.get("CiID") in nodes}
    c = Circuit(Page(number, 0, 0), 9.0)
    expected: dict[str, set[tuple[str, str]]] = defaultdict(set)
    pins_on: dict[str, list[P]] = defaultdict(list)
    wires_on: dict[str, list[tuple[P, P]]] = defaultdict(list)
    supplies: set[tuple[str, P]] = set()
    seen: set[str] = set()

    for sym in doc.iter("CIITSymbolComp"):
        comp = by_id.get(sym.get("CiComponent"))
        if comp is None or comp.tag != "CiComponent":
            continue
        ref = text_of(comp.get("LocalName"))
        art, notes, whole = [], [], _Turn(sym)
        for item in sym.findall("Objects/Item"):
            for e in item:
                art += _drawing(e, whole)
                if e.tag == "CODTextComp" and text_of(e.get("Output")):
                    notes.append(_label(e, whole))
        pins = []
        for e in sym.iter("CIITPinSymbolComp"):
            turn = _Turn(e, whole)
            joint = e.find(".//CIITPinConnectorComp")
            line = e.find(".//CODLineComp")
            if joint is None:
                continue
            at = turn(*_xy(joint, "ptCenterX", "ptCenterY"))
            near = turn(*_xy(line, "pt0X", "pt0Y")) if line is not None else at
            far = turn(*_xy(line, "pt1X", "pt1Y")) if line is not None else at
            inner = max(near, far, key=lambda q: math.dist(q, at))
            name = text_of(e.get("PinName"))
            pins.append((Pin(at, inner, text_of(e.get("PinNumber")) or name,
                             name if e.get("ShowName") == "1" else ""), node_of.get(e.get("PortID"))))
        if len(pins) == 1 and GROUND.search(ref) and pins[0][1]:
            pin, node = pins[0]
            pins_on[node].append(pin.at)
            supplies.add((node, pin.at))
            c.names.append(NetName(nodes[node], pin.at, "power", art=art))
            continue
        shown = {e.tag: e for item in sym.findall("Objects/Item") for e in item if e.tag.startswith("CIITSymTextComp")}
        value = text_of(shown["CIITSymTextCompValue"].get("Output")) if "CIITSymTextCompValue" in shown else ""
        if not ref or not ref[-1].isdigit():
            c.warnings.append({"kind": "designator_changed", "was": ref, "now": f"{ref or 'U'}1"})
            ref = f"{ref or 'U'}1"
        if ref in seen:
            c.warnings.append({"kind": "drawn_twice", "ref": ref, "note": "Another section of the same part?"})
        seen.add(ref)
        part = Part(art, [p for p, _ in pins], ref=ref, value=value,
                    ref_at=_label(shown["CIITSymTextCompName"], whole, ref) if "CIITSymTextCompName" in shown else None,
                    value_at=_label(shown["CIITSymTextCompValue"], whole) if value else None)
        part.numbered = any(e.get("ShowNumber") == "1" for e in sym.iter("CIITPinSymbolComp"))
        numbers = [p.number for p, _ in pins]
        for k, (p, node) in enumerate(pins, 1):
            if numbers.count(p.number) > 1:
                p.number = str(k)
            if node:
                expected[nodes[node]].add((ref, p.number))
                pins_on[node].append(p.at)
        c.parts.append(part)
        c.notes += notes

    for link in doc.iter("CIITLinkComp"):
        pts = [_xy(p, "X", "Y") for p in link.findall("Points/Item")]
        if link.get("Node") in nodes:
            wires_on[link.get("Node")] += [(a, b) for a, b in zip(pts, pts[1:]) if a != b]
        else:
            c.graphics.append(Stroke(pts, 1.0))
    joints = [q for d in (pins_on, wires_on) for v in d.values() for x in v for q in (x if isinstance(x[0], tuple) else (x,))]
    c.grid = next((g for g in GRIDS if all(abs(v / g - round(v / g)) < 0.02 for q in joints for v in q)), 0.5)
    tol = 0.02 * c.grid
    for node in {*pins_on, *wires_on}:
        name, wires, pins = nodes[node], wires_on[node], pins_on[node]
        c.wires += wires
        c.junctions += sorted(netnames.dots(wires, pins, tol))
        others = [w for k, ws in wires_on.items() if k != node for w in ws]
        parts = netnames.pieces(wires, pins, tol)
        for piece in parts:
            if any(n == node and netnames.has(piece, q, tol) for n, q in supplies):
                continue
            if len(parts) > 1 or not name.isdigit():
                at = netnames.free_point(*piece, (piece[1] or [piece[0][0][0]])[0], others, c.grid)
                c.names.append(NetName(name if not name.isdigit() else f"N{name}", at, "label",
                                       netnames.outward(at, piece[0])))
    _page(c)
    return c, {f"{n}@{number}": p for n, p in expected.items()}


def _drawing(e: ET.Element, whole: _Turn) -> list[Stroke]:
    turn = _Turn(e, whole)
    if e.tag in ("CODMultiLineComp", "CODPolygonComp"):
        pts = [turn(*_xy(p, "X", "Y")) for p in e.findall("Points/Item")]
        if e.tag == "CODPolygonComp" and pts:
            pts.append(pts[0])
        return [Stroke(pts, 1.0)] if len(pts) > 1 else []
    if e.tag == "CODLineComp":
        return [Stroke([turn(*_xy(e, "pt0X", "pt0Y")), turn(*_xy(e, "pt1X", "pt1Y"))], 1.0)]
    if e.tag == "CODRectComp":
        (x1, y1), (x2, y2) = _xy(e, "pt0X", "pt0Y"), _xy(e, "pt1X", "pt1Y")
        return [Stroke([turn(*q) for q in ((x1, y1), (x2, y1), (x2, y2), (x1, y2), (x1, y1))], 1.0)]
    if e.tag == "CODEllipseComp":
        (x1, y1), (x2, y2) = _xy(e, "pt0X", "pt0Y"), _xy(e, "pt1X", "pt1Y")
        return [Stroke([turn((x1 + x2) / 2 + (x2 - x1) / 2 * math.cos(k * math.pi / 12),
                             (y1 + y2) / 2 + (y2 - y1) / 2 * math.sin(k * math.pi / 12)) for k in range(25)],
                       1.0, curved=True)]
    return []


def _label(e: ET.Element, whole: _Turn, text: str | None = None) -> Text:
    text = text_of(e.get("Output")) if text is None else text
    size = abs(float(e.get("Font-Height") or 9)) * 0.8
    x, y = _Turn(e, whole)(0, 0)
    return Text(text, x, y + size, 0, size, len(text) * size * 0.6)


def _page(c: Circuit) -> None:
    """Move the drawing so that it starts a margin from the page's corner, by whole grid steps."""
    boxes = [s.box for p in c.parts for s in p.art] + [s.box for n in c.names for s in n.art] + \
            [(*q, *q) for w in c.wires for q in w] + [(*p.at, *p.at) for q in c.parts for p in q.pins]
    left, top = min(b[0] for b in boxes), min(b[1] for b in boxes)
    right, bottom = max(b[2] for b in boxes), max(b[3] for b in boxes)
    g = c.grid
    c.origin = (math.floor(left / g) * g, math.floor(top / g) * g)
    c.page.width, c.page.height = max(right, 0), max(bottom, 0)
