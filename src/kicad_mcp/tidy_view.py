"""A picture of part of a schematic, with the audit's findings marked.

Drawn from the sheet geometry with Pillow, as `pcb_view` draws boards:
wires, part outlines and pins, label names; crossings ringed in red, wires
that detour or run long drawn over in orange.
"""

from __future__ import annotations

from io import BytesIO

from PIL import Image, ImageDraw

from . import sexpr
from .editor import _bounds, _embedded_definitions, _local_points, _placed_unit
from .tidy import Box, SheetGeometry

PX_PER_MM = 10
PAD_MM = 5.0
MAX_SIDE = 2400

PAPER = "#f5f4ef"
WIRE = "#3a8a4a"
BODY = "#8b2a2a"
TEXT = "#22406b"
CROSSING = "#e02020"
LONG = "#f08a00"


def marks(report: dict) -> list[dict]:
    """The audit's findings as picture marks."""
    out = [{"kind": "crossing", "at": c["at"]} for c in report.get("crossings", [])]
    out += [{"kind": "long", "runs": w["runs"]} for w in report.get("long_wires", []) if "runs" in w]
    return out


def sheet_image(geom: SheetGeometry, editor, index, box: Box | None, marks: list[dict]) -> bytes:
    if box is None:
        pts = [p for w in geom.wires for p in (w.a, w.b)] + [p for p, _ in geom.pins.values()]
        box = _bounds(pts) if pts else (0.0, 0.0, 100.0, 100.0)
    left, top = box[0] - PAD_MM, box[1] - PAD_MM
    right, bottom = box[2] + PAD_MM, box[3] + PAD_MM
    scale = min(PX_PER_MM, MAX_SIDE / max(right - left, bottom - top))
    image = Image.new("RGB", (round((right - left) * scale), round((bottom - top) * scale)), PAPER)
    draw = ImageDraw.Draw(image)

    def px(p) -> tuple[float, float]:
        return ((p[0] - left) * scale, (p[1] - top) * scale)

    line = max(1, round(0.25 * scale))
    embedded = _embedded_definitions(editor.tree)
    for symbol in sexpr.children(editor.tree, "symbol"):
        placed = _placed_unit(index, embedded, symbol)
        definition = embedded.get(str(sexpr.value(symbol, "lib_id", "")))
        if placed is None or definition is None:
            continue
        outline = [placed.to_canvas(x, y) for x, y in _local_points(definition, placed.unit, include_pins=False)]
        if outline:
            x0, y0, x1, y1 = _bounds(outline)
            a, b = px((x0, y0)), px((x1, y1))
            draw.rectangle((min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1])),
                           outline=BODY, width=line)
        for pin in placed.pins:
            tip = px(placed.pin_point(pin))
            r = max(1, round(0.4 * scale))
            draw.ellipse((tip[0] - r, tip[1] - r, tip[0] + r, tip[1] + r), outline=BODY)
        if placed.reference and not placed.reference.startswith("#"):
            draw.text(px((placed.x + 1.5, placed.y - 1.5)), placed.reference, fill=BODY)

    for w in geom.wires:
        draw.line((px(w.a), px(w.b)), fill=WIRE, width=line)
    for j in geom.junctions:
        c, r = px(j), max(2, round(0.5 * scale))
        draw.ellipse((c[0] - r, c[1] - r, c[0] + r, c[1] + r), fill=WIRE)
    for label in geom.labels:
        draw.text(px(label.at), label.text, fill=TEXT, anchor="lb")

    for mark in marks:
        if mark["kind"] == "long":
            for a, b in mark["runs"]:
                draw.line((px(a), px(b)), fill=LONG, width=line * 3)
        elif mark["kind"] == "crossing":
            c, r = px(mark["at"]), round(2.0 * scale)
            draw.ellipse((c[0] - r, c[1] - r, c[0] + r, c[1] + r), outline=CROSSING, width=line * 2)

    data = BytesIO()
    image.save(data, format="PNG")
    return data.getvalue()


def area_of(geoms: list[SheetGeometry], nets: set[str], pad: float = 10.0) -> Box | None:
    """The box around the named nets' wires and pins, in every given geometry."""
    pts = []
    for geom in geoms:
        pts += [p for w in geom.wires if w.net in nets for p in (w.a, w.b)]
        pts += [p for key, (p, _) in geom.pins.items() if geom.pin_nets.get(key) in nets]
    if not pts:
        return None
    x0, y0, x1, y1 = _bounds(pts)
    return (x0 - pad, y0 - pad, x1 + pad, y1 + pad)


def before_after(before, after, index, nets: set[str]) -> tuple[bytes, bytes]:
    """PNGs of the same area before and after an edit; `before`/`after` are (editor, geometry)."""
    from .tidy import audit  # noqa: PLC0415

    box = area_of([before[1], after[1]], nets)
    return tuple(sheet_image(geom, editor, index, box, marks(audit(geom, region=box)))
                 for editor, geom in (before, after))
