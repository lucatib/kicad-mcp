# Image import: `import_image` and `import_pdf_image`

## Intent

`import_pdf` reads only vector PDFs. Many schematics exist only as pictures:
screenshots, photos, scans, PDFs that wrap a scan. These two tools rebuild a
KiCad project from them. They are separate tools for now; they will be merged
with `import_pdf` later, so their parameters and report follow `import_pdf`'s.

## Goals

- `import_image(source, ...)`: a PNG, JPEG, BMP, TIFF or WebP schematic to a KiCad project.
- `import_pdf_image(source, pages=None, dpi=300, ...)`: every page of a scanned
  (raster) PDF to a KiCad project, one sheet per page as `import_pdf` does.
- The same output and report shape as `import_pdf`: project, `<name>.kicad_sym`,
  `import_report.json`, `aligned`, `to_review`, `pages_skipped`.

## Non-goals

- No changes to `import_pdf`'s behaviour.
- Footprints and hidden pins: not in a picture, same as a PDF.
- Hand-drawn schematics are not a target of the tracer; the fallback may handle them.

## Anti-goals

- A project that looks complete but is wired wrong without saying so: every
  guess goes into `to_review`, and a project written from the AI's reading is
  marked `reading: "ai"` and `aligned` is never claimed for it against the image.
- Dependencies that need a separate system install (no Tesseract binary).

## Approaches

- A. Trace the image into lines, OCR the text, reuse `pdf/recognise.py`.
  Offline, repeatable, verifiable; weak on poor scans.
- B. The calling AI reads the image and describes the circuit; a writer builds
  the project. Robust on poor scans; no geometry check; needs a second call.
- **C (chosen): A first, B as a fallback** for pages A cannot read.

## Design

### Tracing (A): `src/kicad_mcp/image/`

1. `raster.py`: load the picture (Pillow; PDF pages rendered with `pypdfium2`
   at `dpi`), grayscale, deskew (small rotation from the dominant line angle),
   adaptive threshold to black on white. Pixel size in mm comes from the DPI
   (image metadata, else 300 dpi for `import_image`, the render dpi for PDFs);
   the recogniser measures its own grid, so only proportions matter.
2. `ocr.py`: RapidOCR (`rapidocr-onnxruntime`, pip only) finds text boxes and
   reads them, upright and rotated 90 degrees (vertical labels). Each becomes a
   `reader.Text` (baseline, angle, size from box height, length, per-character
   stops spread evenly). Text pixels are erased before tracing lines.
3. `trace.py`: OpenCV (`opencv-python-headless`). Long horizontal and vertical
   runs (morphological opening) become straight `Stroke`s; the remainder is
   thinned and its contours approximated (`approxPolyDP`) into polyline
   strokes, closed ones marked closed, filled blobs (junction dots, arrows)
   marked filled. Line ends within a few pixels are snapped together, so
   wires that touch in the picture touch in the strokes.
4. The result is a `reader.Page` (mm, y down), handed to `recognise.recognise`
   and the existing writer, net check and ERC, exactly as `import_pdf` does.

The conversion logic shared with `pdf/importer.py` (writing sheets, library,
sym-lib-table, project, netlist check, report) is moved into a function both
use, so `import_pdf`'s output stays byte-identical (checked by its tests).

### Fallback (B)

A page goes to the fallback when tracing raises `NotASchematic`, or finds
parts but no net connects two of them. Then the tool writes nothing for that
page and returns, besides the report, the page image (PNG, downscaled to at
most 2000 px) and `needs_reading`: the page numbers and the JSON shape to fill.

The client then calls the same tool again with `circuit` (JSON, per page):

```json
{"pages": [{"page": 1, "parts": [
  {"ref": "R1", "value": "10k", "pins": [{"number": "1", "name": "", "net": "VCC"},
                                          {"number": "2", "name": "", "net": "N1"}]}
]}]}
```

Pages in `circuit` are written from it; the rest are traced as before. A part
from the AI becomes a box symbol (pins left and right, numbered and named),
placed on a grid in reading order, each pin carrying a net label; power-like
net names (GND, VCC, +3V3 ...) become power symbols. The netlist check compares
KiCad's netlist with the `circuit` given, and the report says `reading: "ai"`.

### Tools (`server.py`)

`import_image(source, output_dir, project_name, overwrite, net_scope, circuit)`
and `import_pdf_image(source, output_dir, project_name, overwrite, pages,
net_scope, dpi, circuit)`, `EDIT` annotation, returning `dict` or
`[dict, Image, ...]` when a page needs reading. `import_pdf_image` also takes a
vector PDF's pages if they are raster-only per page; a page with vector
strokes is listed in `pages_skipped` with "vector: use import_pdf".

### Dependencies

Added to `pyproject.toml`: `opencv-python-headless`, `rapidocr-onnxruntime`,
`pypdfium2`. Imported lazily, so the server starts without them and the
tools say how to install them if missing.

### Tests

- Synthetic: render a known small schematic (KiCad's SVG/PNG plot of a test
  project, generated in the test) and check the traced netlist equals KiCad's.
- Raster PDF: the same picture wrapped in a PDF via Pillow.
- Fallback: a blank or photo-like image returns `needs_reading` and an image;
  a second call with `circuit` writes a project whose netlist matches it.
- `import_pdf` tests unchanged and passing.

## Left to the builder

Threshold and snapping tolerances, OCR confidence cut-off, the box symbol
layout spacing, how far to downscale images for the client.
