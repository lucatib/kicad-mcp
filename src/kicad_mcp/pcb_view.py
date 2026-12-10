"""Read-only views of PCB routing geometry."""
from __future__ import annotations

from io import BytesIO
from math import atan2, cos, hypot, pi, sin
from pathlib import Path

from PIL import Image, ImageDraw

from . import sexpr
from .errors import ToolInputError


def _points(item):
    start = tuple(sexpr.values(item, "start"))
    end = tuple(sexpr.values(item, "end"))
    if str(item[0]) != "arc":
        return [start, end]
    x, y = start
    mx, my = sexpr.values(item, "mid")
    ex, ey = end
    a, b, c, d = mx - x, my - y, ex - x, ey - y
    det = 2 * (a * d - b * c)
    if not det:
        return [start, (mx, my), end]
    cx = x + ((a*a + b*b)*d - (c*c + d*d)*b) / det
    cy = y + (a*(c*c + d*d) - c*(a*a + b*b)) / det
    angle = atan2(y - cy, x - cx)
    sweep = (atan2(ey - cy, ex - cx) - angle) % (2*pi)
    if (atan2(my - cy, mx - cx) - angle) % (2*pi) > sweep:
        sweep -= 2*pi
    radius = hypot(x - cx, y - cy)
    return [(cx + radius*cos(angle + sweep*i/64), cy + radius*sin(angle + sweep*i/64))
            for i in range(65)]


def net_image(path: Path, net: str, layer: str | None) -> tuple[dict, bytes]:
    board = sexpr.parse(path.read_text(encoding="utf-8-sig"))
    legacy_names = {row[1]: row[2] for row in sexpr.children(board, "net") if len(row) == 3}
    stack = [str(row[1]) for row in sexpr.values(board, "layers")
             if str(row[1]).endswith(".Cu")]
    # The file can list B.Cu before the inner layers.
    stack.sort(key=lambda name: (name == "B.Cu", name != "F.Cu",
                                int(name[2:-3]) if name.startswith("In") and name[2:-3].isdigit() else 0))
    if layer and layer not in stack:
        raise ToolInputError(f"Unknown copper layer {layer!r}.", remedy=f"Use one of: {', '.join(stack)}.")
    shapes = []
    for kind in ("segment", "arc", "via"):
        for item in sexpr.children(board, kind):
            name = sexpr.value(item, "net")
            name = legacy_names.get(name, name)
            if kind == "via":
                layers = list(sexpr.values(item, "layers"))
                if len(layers) == 2 and all(side in stack for side in layers):
                    lo, hi = sorted(stack.index(side) for side in layers)
                    layers = stack[lo:hi+1]
                points = [tuple(sexpr.values(item, "at"))[:2]]
                width = sexpr.value(item, "size")
            else:
                layers = [sexpr.value(item, "layer")]
                points = _points(item)
                width = sexpr.value(item, "width")
            if not layer or layer in layers:
                shapes.append((name == net, points, width))
    selected = [(points, width) for match, points, width in shapes if match]
    if not selected:
        raise ToolInputError(f"No tracks or vias found for net {net!r} on the selected layers.")
    left = min(x - w/2 for points, w in selected for x, _ in points) - 1
    right = max(x + w/2 for points, w in selected for x, _ in points) + 1
    top = min(y - w/2 for points, w in selected for _, y in points) - 1
    bottom = max(y + w/2 for points, w in selected for _, y in points) + 1
    scale = 960 / max(right-left, bottom-top)
    image = Image.new("RGB", (round((right-left)*scale), round((bottom-top)*scale)), "#17212b")
    draw = ImageDraw.Draw(image)
    for match, points, width in sorted(shapes, key=lambda shape: shape[0]):
        if (max(x for x, _ in points) + width/2 < left or min(x for x, _ in points) - width/2 > right
                or max(y for _, y in points) + width/2 < top or min(y for _, y in points) - width/2 > bottom):
            continue
        pixels = [((x-left)*scale, (y-top)*scale) for x, y in points]
        color = "#ffcf57" if match else "#596b7d"
        radius = max(1, width*scale/2)
        if len(pixels) > 1:
            draw.line(pixels, fill=color, width=round(2*radius), joint="curve")
        for x, y in (pixels[0], pixels[-1]):
            draw.ellipse((x-radius, y-radius, x+radius, y+radius), fill=color)
    data = BytesIO()
    image.save(data, format="PNG")
    return {"net": net, "layer": layer, "highlighted_items": len(selected)}, data.getvalue()
