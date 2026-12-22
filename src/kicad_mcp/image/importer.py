"""import_image and import_pdf_image: a schematic picture, or a scanned PDF, to a KiCad project.

Each page is traced first (image.trace): the picture becomes the strokes and
words a vector PDF would have given, and pdf.recognise and pdf.project do the
rest exactly as for import_pdf. A page the tracer cannot read (no wiring that
joins two parts) is handed to the AI client instead: nothing is written, the
page images come back with the shape of the reading wanted, and a second call
with `circuit` writes those pages from the reading.
"""

from __future__ import annotations

import io
import math
import re
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from pathlib import Path

from ..errors import ToolInputError
from ..pdf import reader, recognise, target
from ..pdf.project import out_dir, place
from . import raster, reading, trace

SUFFIXES = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff", ".webp"}
MAX_SIDE = 2000          # px: the longest side of a page image sent back for reading
SURE_SHARE = 0.8         # a traced page is written only when this share of its parts has a designator, and
                         # every designator read on it became a part; else the AI reads it
NO_DOT, DOT = 0.1, 0.5    # share of a crossing's surroundings, off the two lines, that is inked: up to NO_DOT
                          # the wires just cross, from DOT a junction dot joins them, between it cannot be told
DESIGNATOR = re.compile(r"(R|C|L|D|Q|U|J|P|K|F|T|X|Y|Z|SW|TP|IC|LED|CN|FB|RV|BT|JP|RN|VR|M|H|S|FL)\d{1,4}[A-Z]?")

HOW = ("Read each page image and call this tool again with the same arguments and circuit=<the schema filled "
       "in for those pages>. Give every part with its designator, value and every pin (number, name, net); "
       "pins wired together share one net name.")


def convert_image(install, source, output_dir=None, project_name=None, overwrite: bool = False,
                  net_scope: str = "global", circuit=None, mode: str = "auto", project: str | None = None,
                  dpi: float | None = None):
    src = Path(source).expanduser()
    if not src.is_file() or src.suffix.lower() not in SUFFIXES:
        raise ToolInputError(f"No schematic image at {src}.",
                             remedy="Pass a PNG, JPEG, BMP, TIFF or WebP file; for a PDF use import_pdf_image.")
    _check_scope(net_scope)
    if dpi is not None and not 50 <= dpi <= 2400:
        raise ToolInputError(f"dpi must be between 50 and 2400, not {dpi}.")
    where = _where(src, output_dir, project_name, overwrite, mode, project)
    return _convert(install, src, where, [raster.load_image(src, dpi)], [], net_scope, circuit)


def convert_pdf_image(install, source, output_dir=None, project_name=None, overwrite: bool = False,
                      pages: list[int] | None = None, net_scope: str = "global", dpi: float = 300, circuit=None,
                      mode: str = "auto", project: str | None = None):
    src = Path(source).expanduser()
    if not src.is_file() or src.suffix.lower() != ".pdf":
        raise ToolInputError(f"No PDF at {src}.", remedy="Pass the path of a .pdf file.")
    _check_scope(net_scope)
    if not 72 <= dpi <= 1200:
        raise ToolInputError(f"dpi must be between 72 and 1200, not {dpi}.")
    where = _where(src, output_dir, project_name, overwrite, mode, project)
    read = reader.read(src, pages)
    # a page whose text was plotted as strokes (P-CAD, some PDF printers) has lines but no words: OCR reads it
    vector = [p.number for p in read if p.strokes and p.texts and not p.images]
    skipped = [{"page": n, "why": "vector: use import_pdf"} for n in vector]
    wanted = [p.number for p in read if p.number not in vector]
    if not wanted:
        raise ToolInputError(f"Every page of {src.name} asked for is drawn in vector form, not scanned: "
                             "import_pdf reads it.",
                             remedy="Use import_pdf for this PDF: it reads the drawing exactly.")
    return _convert(install, src, where, raster.render_pdf(src, wanted, dpi), skipped, net_scope, circuit)


def _where(src: Path, output_dir, project_name, overwrite: bool, mode: str, project) -> dict:
    """Where the pages go, as place() takes it; a bad mode or a folder in the way is refused before reading."""
    target.check(mode, project)
    if mode == "new":
        out_dir(src, output_dir, project_name, overwrite)
    return {"mode": mode, "project": project, "output_dir": output_dir, "project_name": project_name,
            "overwrite": overwrite}


def _convert(install, src: Path, where: dict, rasters: list, skipped: list[dict], net_scope: str, circuit):
    given = reading.parse(circuit) if circuit is not None else {}
    numbers = {r.number for r in rasters}
    stray = sorted(set(given) - numbers)
    if stray:
        raise ToolInputError(f"circuit gives page {stray[0]}, which is not among the pages read: {sorted(numbers)}.")
    circuits, needs, how, checks, unsure = [], [], {}, [], []
    for r in rasters:
        if r.number in given:
            circuits.append(reading.to_circuit(r.number, given[r.number]))
            how[r.number] = "ai"
            continue
        page = trace.page_of(r)
        unsure += [dict(page=r.number, **u) for u in getattr(page, "ocr_unsure", [])]
        try:
            c = recognise.recognise(page)
        except recognise.NotASchematic:
            needs.append(r)
            continue
        check = _trace_check(c, r)
        checks.append(check)
        if not _accepted(c, r, check):
            needs.append(r)
            continue
        circuits.append(c)
        how[r.number] = "trace"
    if needs:
        return [{"needs_reading": {"pages": [r.number for r in needs], "schema": reading.SCHEMA, "how": HOW},
                 "pages_traced": sorted(n for n, k in how.items() if k == "trace"),
                 "pages_skipped": skipped,
                 "trace_check": checks,
                 "note": "Nothing was written: on these pages the tracer found no wiring, too few of the "
                         "parts whose designators it read, a crossing it cannot tell joined or apart, or a "
                         "wire end that meets nothing (trace_check)."},
                *(_page_image(r) for r in needs)]
    kinds = set(how.values())
    extra = {"reading": kinds.pop() if len(kinds) == 1 else "mixed",
             "pages_read_by_ai": sorted(n for n, k in how.items() if k == "ai"),
             "skew_deg": {r.number: r.skew_deg for r in rasters if r.skew_deg},
             "dpi": _dpi(rasters),
             "trace_check": checks,
             "ocr_unsure": unsure[:50],
             "image_limits": [
                 "Text is read by OCR: check values and names in to_review, ocr_unsure and on the sheet.",
                 "For traced pages `aligned` proves the writing, not the tracing: a wire the tracer joined "
                 "wrongly is wrong in both. trace_check says how many parts were found.",
                 "Pages read by the AI are drawn as boxes joined by net labels, not as the picture drew them; "
                 "their netlist check compares the written project with that reading, not with the picture.",
             ]}
    return place(install, circuits, source=src, net_scope=net_scope, skipped=skipped, extra=extra, **where)


def _run(ink, x: int, y: int, vertical: bool, reach: int):
    """The ink run across a line passing near (x, y): (thickness, centre) in pixels, or None.

    Not vertical: the column at x is scanned for a level line near y; vertical: the row at y for an
    upright line near x. The shortest run within reach is the line."""
    h, w = ink.shape
    if not (0 <= x < w and 0 <= y < h):
        return None
    lo = max(0, (x if vertical else y) - reach)
    line = ink[y, lo:x + reach + 1] if vertical else ink[lo:y + reach + 1, x]
    best, k = None, 0
    while k < len(line):
        if line[k]:
            j = k
            while j < len(line) and line[j]:
                j += 1
            if best is None or j - k < best[0]:
                best = (j - k, lo + (k + j - 1) / 2)
            k = j
        k += 1
    return best


def _thickness(ink, x: int, y: int, vertical: bool, reach: int) -> int | None:
    run = _run(ink, x, y, vertical, reach)
    return run[0] if run else None


def _crossing_kind(ink, cx: float, cy: float, lw: int) -> str:
    """'dot', 'none' or 'unsure' for two wires crossing at (cx, cy), in pixels.

    The two lines' own thickness is measured away from the point; around it, only ink off both lines
    counts. A plain crossing leaves none there, a junction dot fills it."""
    import numpy as np
    off = int(6 * lw) + 3
    ix, iy = int(round(cx)), int(round(cy))
    runs_h = [q for q in (_run(ink, ix - off, iy, False, 2 * lw + 2), _run(ink, ix + off, iy, False, 2 * lw + 2)) if q]
    runs_v = [q for q in (_run(ink, ix, iy - off, True, 2 * lw + 2), _run(ink, ix, iy + off, True, 2 * lw + 2)) if q]
    th, tv = (min(q[0] for q in runs_h) if runs_h else lw), (min(q[0] for q in runs_v) if runs_v else lw)
    # the point where the drawn lines cross, from their own ink: the trace may be a pixel off
    if runs_h:
        cy = sum(q[1] for q in runs_h) / len(runs_h)
    if runs_v:
        cx = sum(q[1] for q in runs_v) / len(runs_v)
    ix, iy = int(round(cx)), int(round(cy))
    rad = max(2.5, 2.5 * max(th, tv))
    best = None
    for dx in (-1, 0, 1):
        for dy in (-1, 0, 1):
            x, y = cx + dx, cy + dy
            x0, y0 = int(max(0, x - rad - 1)), int(max(0, y - rad - 1))
            win = ink[y0:int(y + rad + 2), x0:int(x + rad + 2)]
            yy, xx = np.ogrid[y0:y0 + win.shape[0], x0:x0 + win.shape[1]]
            around = ((xx - x) ** 2 + (yy - y) ** 2 <= rad * rad) & (np.abs(yy - y) > th / 2 + 0.5) & \
                (np.abs(xx - x) > tv / 2 + 0.5)
            if around.sum() < 4:
                continue
            share = float(win[around].mean())
            best = share if best is None else min(best, share)
    by_share = "unsure" if best is None else "none" if best <= NO_DOT else "dot" if best >= DOT else "unsure"
    # how much each line thickens just beside the point: a dot widens it, a plain crossing does not
    bulge = 0
    for d in range(int(tv // 2) + 1, int(tv // 2) + 2 + th):
        for x in (ix - d, ix + d):
            t = _thickness(ink, x, iy, False, 3 * lw + 3)
            bulge = max(bulge, (t or 0) - th)
    for d in range(int(th // 2) + 1, int(th // 2) + 2 + tv):
        for y in (iy - d, iy + d):
            t = _thickness(ink, ix, y, True, 3 * lw + 3)
            bulge = max(bulge, (t or 0) - tv)
    t0 = max(th, tv)
    by_bulge = "none" if bulge <= 0.25 * t0 else "dot" if bulge >= max(2, 0.8 * t0) else "unsure"
    return by_share if by_share == by_bulge else "unsure"


def _ink_beyond(r, end, start, lw: int):
    """Where the ink goes on past a wire's end, along it, in mm; None when it stops at the end.

    The trace may stop short of the drawn line: that matters only if the line leads somewhere."""
    mm = r.mm_per_px
    ex, ey, sx, sy = end[0] / mm, end[1] / mm, start[0] / mm, start[1] / mm
    n = math.hypot(ex - sx, ey - sy) or 1.0
    ux, uy = (ex - sx) / n, (ey - sy) / n
    h, w = r.ink.shape

    def inked(t):
        x, y = int(round(ex + ux * t)), int(round(ey + uy * t))
        return 0 <= y < h and 0 <= x < w and r.ink[y, x]

    first = range(int(2 * lw) + 2, int(5 * lw) + 4)
    if sum(inked(t) for t in first) < 0.6 * len(first):
        return None
    t, gap = first[-1], 0
    while gap <= lw + 1 and t < 4000:
        t += 1
        gap = 0 if inked(t) else gap + 1
    t -= gap
    return (ex + ux * t) * mm, (ey + uy * t) * mm


def _trace_check(c: recognise.Circuit, r=None) -> dict:
    """How much of the page the tracer turned into parts: designators read but left as loose text mean
    parts it did not see."""
    named = [p for p in c.parts if p.ref]
    unplaced = sorted({t.text for t in c.notes if DESIGNATOR.fullmatch(t.text)})
    out = {"page": c.page.number, "parts": len(c.parts), "with_designator": len(named),
           "designators_unplaced": unplaced}
    if r is not None:
        out.update(_connections(c, r))
    return out


def _accepted(c: recognise.Circuit, r, check: dict | None = None) -> bool:
    """The traced page may be written: wired, its parts found, and every connection certain."""
    check = check or _trace_check(c, r)
    return _wired(c) and _sure(check) and not check["crossings_unsure"] and not check["dangling_ends"]


def _connections(c: recognise.Circuit, r) -> dict:
    """Connections checked against the picture itself, in proportion to its line width, so whatever its scale.

    Where two wires cross, a dot means joined and none means apart: the ink around the point must say the
    same as the reading did. A wire end that meets nothing (no pin, wire, name or no-connect) means the
    trace broke a wire or lost a pin."""
    tol = 0.02 * c.grid
    mm = r.mm_per_px
    level = sorted((min(a[0], b[0]), max(a[0], b[0]), a[1]) for a, b in c.wires if abs(a[1] - b[1]) <= tol)
    upright = sorted((a[0], min(a[1], b[1]), max(a[1], b[1])) for a, b in c.wires if abs(a[0] - b[0]) <= tol)
    xs = [u[0] for u in upright]
    ends = Counter(q for w in c.wires for q in w)
    points = {q for q, n in ends.items() if n >= 4}
    for x0, x1, y in level:
        for x, y0, y1 in upright[bisect_left(xs, x0 + tol):bisect_right(xs, x1 - tol)]:
            if y0 + tol < y < y1 - tol:
                points.add((x, y))
    from .trace import line_width
    lw = line_width(r.ink)
    unsure = []
    for q in sorted(points):
        seen = _crossing_kind(r.ink, q[0] / mm, q[1] / mm, lw)
        joined = any(math.dist(q, j) <= tol for j in c.junctions)
        if seen != ("dot" if joined else "none"):
            unsure.append({"at_mm": [round(q[0], 2), round(q[1], 2)], "seen": seen,
                           "read_as": "joined" if joined else "crossing"})

    touch = [pin.at for b in c.parts for pin in b.pins] + [n.at for n in c.names] + list(c.no_connects) \
        + list(c.junctions)
    near = defaultdict(list)
    for t in touch:
        near[(round(t[0] / c.grid), round(t[1] / c.grid))].append(t)
    by_y, by_x = defaultdict(list), defaultdict(list)
    for x0, x1, y in level:
        by_y[round(y / c.grid)].append((x0, x1, y))
    for x, y0, y1 in upright:
        by_x[round(x / c.grid)].append((x, y0, y1))
    other = {}
    for a, b in c.wires:
        other[a], other[b] = b, a
    boxes = [b.box for b in c.parts if b.art]
    wire_pts = [w for w in c.wires]

    def something_at(f) -> bool:
        """A pin, a name, a part or a wire where the ink past an end leads."""
        g = c.grid
        if any(math.dist(f, t) <= 0.5 * g for t in touch):
            return True
        if any(b[0] - 0.5 * g <= f[0] <= b[2] + 0.5 * g and b[1] - 0.5 * g <= f[1] <= b[3] + 0.5 * g for b in boxes):
            return True
        return any(recognise.seg_dist(f, a, b) <= 0.5 * g for a, b in wire_pts)

    dangling = []
    for q, n in ends.items():
        if n > 1:
            continue
        f = _ink_beyond(r, q, other[q], lw)
        if f is None or not something_at(f):
            continue                       # joined, or the line stops there or runs out into nothing
        k = (round(q[0] / c.grid), round(q[1] / c.grid))
        if any(math.dist(q, t) <= tol for t in near.get(k, ())):
            continue
        if any(abs(y - q[1]) <= tol and x0 + tol < q[0] < x1 - tol for x0, x1, y in by_y.get(k[1], ())) or \
                any(abs(x - q[0]) <= tol and y0 + tol < q[1] < y1 - tol for x, y0, y1 in by_x.get(k[0], ())):
            continue
        dangling.append([round(q[0], 2), round(q[1], 2)])
    return {"crossings_checked": len(points), "crossings_unsure": unsure[:20], "dangling_ends": sorted(dangling)[:20]}


def _sure(check: dict) -> bool:
    named, parts, loose = check["with_designator"], check["parts"], len(check["designators_unplaced"])
    # every designator read must have become a part: one part missed is a wrong circuit
    return parts > 0 and named >= SURE_SHARE * parts and loose == 0


def _dpi(rasters: list) -> float | dict:
    used = {r.number: round(25.4 / r.mm_per_px, 1) for r in rasters}
    values = set(used.values())
    return (lambda v: int(v) if v == int(v) else v)(values.pop()) if len(values) == 1 else used


def _check_scope(net_scope: str) -> None:
    if net_scope not in ("global", "page"):
        raise ToolInputError(f"net_scope must be 'global' or 'page', not {net_scope!r}.")


def _wired(c: recognise.Circuit) -> bool:
    """Some net joins pins of two different parts: the tracer found real wiring."""
    keys = {id(p): f"#{k}" for k, p in enumerate(c.parts)}
    return any(len({ref for ref, _ in pins}) > 1 for pins in recognise.netlist([c], keys).values())


def _page_image(r: raster.Raster):
    from mcp.server.mcpserver import Image as McpImage
    from PIL import Image

    img = Image.fromarray(r.gray)
    if max(img.size) > MAX_SIDE:
        scale = MAX_SIDE / max(img.size)
        img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return McpImage(data=buf.getvalue(), format="png")
