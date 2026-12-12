"""KiCad's SVG plots as PNGs.

rsvg-convert draws them where it is installed, else resvg, a Python package
among this project's dependencies. wxPython is no help: the one in KiCad for
Windows comes without its SVG module.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

from .errors import ToolInputError

_ROOT = re.compile(r"<svg\b[^>]*>", re.S)
_WIDTH_MM = re.compile(r'<svg\b[^>]*?\swidth="([\d.]+)mm"', re.S)


def _cropped(text: str, crop_mm: tuple[float, float, float, float]) -> str:
    """The same drawing on a page that is only the window x0, y0, x1, y1 of the
    first. KiCad's user unit is the millimetre, so the window is the viewBox."""
    x0, y0, x1, y1 = crop_mm
    w, h = x1 - x0, y1 - y0

    def root(match: re.Match) -> str:
        tag = re.sub(r'\s(?:width|height|viewBox)="[^"]*"', "", match.group(0))
        return f'<svg width="{w}mm" height="{h}mm" viewBox="{x0} {y0} {w} {h}"{tag[len("<svg"):]}'

    return _ROOT.sub(root, text, count=1)


def to_png(svg: Path, png: Path, *, dpi: float | None = None, width_px: int | None = None,
           crop_mm: tuple[float, float, float, float] | None = None) -> None:
    """Draw `svg` into `png`, at `dpi` or `width_px` wide, on a transparent page.
    `crop_mm` (x0, y0, x1, y1) keeps only that window of a page plotted in mm."""
    if crop_mm:
        cropped = png.with_suffix(".crop.svg")
        cropped.write_text(_cropped(svg.read_text(encoding="utf-8"), crop_mm), encoding="utf-8")
        source = cropped
    else:
        source = svg
    if rsvg := shutil.which("rsvg-convert"):
        size = ["-w", str(width_px)] if width_px else ["-d", str(dpi), "-p", str(dpi)]
        r = subprocess.run([rsvg, *size, "-o", str(png), str(source)], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=300,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if r.returncode != 0 or not png.is_file():
            raise ToolInputError(f"rsvg-convert could not draw {svg.name}: "
                                 f"{r.stderr.decode(errors='replace').strip()[:300]}")
        return
    try:
        import resvg_py  # noqa: PLC0415
    except ImportError as exc:
        raise ToolInputError("No SVG renderer: neither resvg-py nor rsvg-convert is installed.",
                             remedy="Run `pip install -e .` again in the server's venv "
                                    "(resvg-py is a dependency), then reconnect the server.") from exc
    if width_px:
        # resvg's own width option rounds the page's proportions; a dpi does not.
        page = _WIDTH_MM.search(source.read_text(encoding="utf-8"))
        dpi = width_px * 25.4 / float(page.group(1)) if page else 96.0
    try:
        # KiCad plots texts as shapes, so the system's fonts need not be read.
        data = resvg_py.svg_to_bytes(svg_path=str(source), dpi=dpi, skip_system_fonts=True)
    except ValueError as exc:
        raise ToolInputError(f"resvg could not draw {svg.name}: {exc}") from exc
    png.write_bytes(data)
