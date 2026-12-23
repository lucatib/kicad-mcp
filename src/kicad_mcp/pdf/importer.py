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
from . import reader, recognise, target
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
    circuits, skipped = [], []
    drawings = []
    for page in read:
        if not page.strokes and page.images:
            skipped.append({"page": page.number, "why": "a scanned image: there are no lines to read"})
            continue
        if page.strokes and not page.texts:
            skipped.append({"page": page.number, "why": "its text is drawn as strokes: import_pdf_image reads it by OCR"})
            continue
        drawings.append(page)
    for page, circuit in zip(drawings, recognise.recognise_pages(drawings)):
        if circuit is None:
            skipped.append({"page": page.number, "why": "no wiring found"})
        else:
            circuits.append(circuit)
    if not circuits:
        scanned = any("scanned" in s["why"] or "OCR" in s["why"] for s in skipped)
        raise ToolInputError(
            f"No schematic could be read from {src.name}: " + "; ".join(f"page {s['page']}: {s['why']}" for s in skipped),
            remedy="This needs a PDF with its lines and its text in it; for a scan, or text drawn as strokes, use "
                   "import_pdf_image." if scanned
            else "Check that the PDF is a schematic.")

    return place(install, circuits, source=src, mode=mode, project=project, output_dir=output_dir,
                 project_name=project_name, overwrite=overwrite, net_scope=net_scope, skipped=skipped)
