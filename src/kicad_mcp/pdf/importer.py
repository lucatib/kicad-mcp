"""import_pdf: a schematic printed to PDF, by any CAD program, to a KiCad project.

A PDF keeps only what was drawn: strokes and text. recognise.py rebuilds the
circuit from them (parts, pins, wires, net names); to_kicad.py writes it. The
check afterwards compares KiCad's netlist of the written project with the
netlist read off the page's geometry, so it proves the writing, not the
reading: a pin the reader missed is missing from both. What the reader was
unsure of is listed in the report for a person to look at.
"""

from __future__ import annotations

from pathlib import Path

from ..errors import ToolInputError
from ..image import ocr
from . import marked, pictured, plotted, reader, recognise, target
from .project import out_dir, place


def convert(install, source: str | Path, output_dir: str | Path | None = None, project_name: str | None = None,
            overwrite: bool = False, pages: list[int] | None = None, net_scope: str = "global",
            mode: str = "auto", project: str | None = None) -> dict:
    src = Path(source).expanduser()
    if not src.is_file() or src.suffix.lower() != ".pdf":
        raise ToolInputError(f"No PDF at {src}.", remedy="Pass the path of a .pdf file.")
    if net_scope not in ("global", "page"):
        raise ToolInputError(f"net_scope must be 'global' or 'page', not {net_scope!r}.")
    target.check(mode, project)
    if mode == "new":
        out_dir(src, output_dir, project_name, overwrite)      # a folder in the way is refused before reading

    read = reader.read(src, pages)
    circuits, skipped, read_by_ocr = [], [], []
    drawings = []
    for page in read:
        if not page.strokes and page.images:
            skipped.append({"page": page.number, "why": "a scanned image: there are no lines to read"})
            continue
        if page.images >= pictured.FEW and len(page.texts) < 0.1 * page.images:
            if not ocr.available():
                skipped.append({"page": page.number, "why": "its words are pictures, which takes OCR to read, and that is "
                                                            "not installed"})
                continue
            if pictured.read_pictured(page, src, ocr._recognise):
                read_by_ocr.append(page.number)
                drawings.append(page)
                continue
        if plotted.is_plotted(page):
            if not ocr.available():
                skipped.append({"page": page.number, "why": "its text is drawn as strokes, which takes OCR to read, and "
                                                            "that is not installed"})
                continue
            if plotted.read_plotted(page, ocr._recognise):
                read_by_ocr.append(page.number)
            elif not page.texts:
                skipped.append({"page": page.number, "why": "no words in it, as text or by OCR of its strokes: "
                                                            "import_pdf_image reads it as a picture"})
                continue
        elif plotted.is_filled(page):
            plotted.as_lines(page)
            if ocr.available() and plotted.read_plotted(page, ocr._recognise):   # pin names may be drawn as well
                read_by_ocr.append(page.number)
                page.lettered = False                          # its symbols keep to the grid as others do
        drawings.append(page)
    for page, circuit in zip(drawings, recognise.recognise_pages(drawings)):
        if page.number in read_by_ocr:                         # such plots mark their pins, and seldom keep to a grid
            circuit = max(marked.recognise(page), circuit, key=_named)
        if circuit is None:
            skipped.append({"page": page.number, "why": "no wiring found"})
        else:
            circuits.append(circuit)
    if not circuits:
        scanned = any("scanned" in s["why"] or "no words" in s["why"] for s in skipped)
        raise ToolInputError(
            f"No schematic could be read from {src.name}: " + "; ".join(f"page {s['page']}: {s['why']}" for s in skipped),
            remedy='Install the image extra: pip install "kicad-mcp[image]".' if any("not installed" in s["why"] for s in skipped)
            else "This needs a PDF with its lines in it; for a scan, or words it cannot tell, use import_pdf_image." if scanned
            else "Check that the PDF is a schematic.")

    return place(install, circuits, source=src, mode=mode, project=project, output_dir=output_dir,
                 project_name=project_name, overwrite=overwrite, net_scope=net_scope, skipped=skipped,
                 extra={"text_read_by_ocr_on_pages": read_by_ocr} if read_by_ocr else None)


def _named(c: recognise.Circuit | None) -> int:
    """How many parts of a page have a name and pins to join."""
    return sum(bool(p.ref) and len(p.pins) > 1 for p in c.parts) if c else -1
