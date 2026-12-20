# Image Import Implementation Plan

## Verification · 2026-12-20

[x] records the delivered outcome or current equivalent. [-] marks an
obsolete intermediate step. Original instructions below are historical.
No original red test runs or exact commit sequence are asserted.

Tasks 1–6 shipped together in 9c6f61a. See pdf/project.py, image/
(_deps, raster, ocr, trace, reading, importer), server.py, README and
tests/test_{pdf,image}_import.py. Runtime and OCR changes followed in
406cae3 and 96ba625. The three packages are now the image extra in
pyproject.toml. The old editable install command alone is insufficient.
The pre-extraction baseline and intermediate test counts were not
recreated. Current PDF and raster tests exercise the shared writer.

Full run started at 142d2cf before the three new tests were collected.
`pytest -n 4 -m "" -q -rs` included slow tests, with 1,353 passed and
56 skipped outside these five plans. A separate run on the updated
checkout (1b98879) passed all five TestVerifiedTool cases and all
three new tests.

**Goal:** Two new MCP tools, `import_image` and `import_pdf_image`, that rebuild a KiCad project from a raster schematic (picture or scanned PDF), tracing it first and falling back to the calling AI's reading.

**Architecture:** A raster page becomes a `pdf.reader.Page` (OCR text + traced strokes), so `pdf.recognise` and the `pdf.to_kicad` writer do the rest unchanged. The project-writing half of `pdf/importer.convert` is moved into a shared `write_project`. Pages the tracer cannot read are returned to the client as images with `needs_reading`; a second call with `circuit` JSON builds a synthetic `recognise.Circuit` (box parts, a label on every pin) that goes through the same writer.

**Tech Stack:** Python 3.10+, numpy, Pillow, `opencv-python-headless`, `rapidocr-onnxruntime`, `pypdfium2`, MCP `Image`.

**Spec:** `docs/superpowers/specs/2026-12-13-image-import-design.md`

## Global Constraints

- Branch `feat/import-image`. Do not commit: the user commits only when they say so (no commit steps here).
- `import_pdf`'s output and tests must not change.
- New dependencies, all pip-only: `opencv-python-headless`, `rapidocr-onnxruntime`, `pypdfium2`. No Tesseract.
- Imported lazily: the server starts without them; a missing one raises `ToolInputError` naming `pip install <package>`.
- Images without DPI metadata are taken as 300 dpi; `import_pdf_image` default `dpi=300`.
- Images returned to the client: PNG, longest side at most 2000 px.
- A project from the AI's reading: `reading: "ai"` in the report and `aligned` is not claimed against the image (it compares against the `circuit` given).
- Run tests with `.venv\Scripts\python -m pytest <path> -n0`; slow ones add `-m slow`.

## Review Focus

- A photo taken at an angle or a scan rotated a few degrees: deskew must straighten it before line extraction (Task 2 test `test_a_tilted_scan_is_straightened`).
- Text that touches a wire (a label standing on its wire): erasing OCR boxes must not cut the wire (Task 4 test `test_text_boxes_do_not_cut_wires`).
- A dark-on-light assumption broken by a white-on-black image (inverted screenshot): invert when most pixels are dark (Task 2 test `test_white_on_black_is_inverted`).
- A `circuit` JSON with a pin on a net nothing else uses, or a part with no pins: written as a single-pin net / warned in `to_review`, never a crash (Task 6 test `test_reading_with_odd_parts`).
- A huge scan (A0 at 600 dpi): returned image downscaled to 2000 px and processing stays bounded (Task 6 test `test_page_image_is_downscaled`).

---

### Task 1: Share the project writer between import_pdf and the image tools

**Files:**
- Create: `src/kicad_mcp/pdf/project.py`
- Modify: `src/kicad_mcp/pdf/importer.py` (`convert`: keep argument checks and reading; everything from `out.mkdir` to the report goes to `write_project`)
- Test: `tests/test_pdf_import.py` (unchanged, must stay green)

**Interfaces:**
- Produces: `write_project(install, circuits: list[recognise.Circuit], *, source: Path, out: Path, name: str, net_scope: str, overwrite: bool, skipped: list[dict], extra: dict | None = None, expected: dict[str, set[tuple[str, str]]] | None = None) -> dict` — writes sheets, library, sym-lib-table, `.kicad_pro`, runs the netlist check against `expected` (default: `recognise.netlist(...)` of the circuits, as today) and ERC, writes `import_report.json`, returns the report. `extra` keys are merged into the report before writing.
- Produces: `out_dir(src: Path, output_dir, project_name, overwrite) -> tuple[str, Path]` — the name sanitising and not-empty check now in `convert`.

- [-] **Step 1:** Run `.venv\Scripts\python -m pytest tests/test_pdf_import.py -n0 -m ""` and record the result as the baseline (KiCad tests may skip).
- [x] **Step 2:** Move the code into `project.py` with the signatures above; `convert` calls `out_dir`, reads, then `write_project(...)`. No behaviour change.
- [-] **Step 3:** Re-run the command from Step 1. Expected: same passes and skips as the baseline.

### Task 2: Raster loading

**Files:**
- Create: `src/kicad_mcp/image/__init__.py`, `src/kicad_mcp/image/raster.py`, `src/kicad_mcp/image/_deps.py`
- Modify: `pyproject.toml` (dependencies; description gains "schematic images")
- Test: `tests/test_image_import.py`

**Interfaces:**
- Produces: `_deps.need(module: str, package: str)` → the imported module, or `ToolInputError(f"{package} is needed", remedy=f"pip install {package}")`.
- Produces: `@dataclass Raster: number: int; gray: np.ndarray (uint8, H×W); ink: np.ndarray (bool, True = drawn); mm_per_px: float; skew_deg: float`.
- Produces: `load_image(path: Path, dpi: float | None = None) -> Raster` (number 1; dpi from `PIL.Image.info["dpi"]`, else 300).
- Produces: `render_pdf(path: Path, pages: list[int] | None, dpi: float) -> list[Raster]` via `pypdfium2` (`page.render(scale=dpi/72)`); wrong page numbers raise `ToolInputError` like `reader.read`.
- Produces: `prepare(gray: np.ndarray, number: int, mm_per_px: float) -> Raster`: invert if mean < 128, deskew (angle from `cv2.HoughLinesP` on the thresholded image, median of near-horizontal/vertical line angles, rotate if `0.1 < |angle| < 10` degrees), `cv2.adaptiveThreshold` (Gaussian, block ≈ 1/40 of the short side rounded to odd, C=15) to `ink`.
- Produces in tests: helpers `regulator_pdf_path(tmp_path) -> Path` (writes `test_pdf_import.regulator().pdf()`, imported with `from test_pdf_import import regulator`) and `regulator_png(tmp_path, dpi=300) -> Path` (renders that PDF with `pypdfium2` at `dpi` to grayscale PNG, saved with `dpi=(dpi, dpi)`).

- [x] **Step 1: Write tests**

```python
def test_image_dpi_sets_the_scale(tmp_path):
    r = raster.load_image(regulator_png(tmp_path, dpi=200))
    assert r.mm_per_px == pytest.approx(25.4 / 200, rel=1e-3)
    assert r.ink.dtype == bool and 0.001 < r.ink.mean() < 0.2

def test_white_on_black_is_inverted(tmp_path):
    p = regulator_png(tmp_path); img = Image.open(p); ImageOps.invert(img.convert("L")).save(p)
    assert 0.001 < raster.load_image(p).ink.mean() < 0.2

def test_a_tilted_scan_is_straightened(tmp_path):
    p = regulator_png(tmp_path); Image.open(p).convert("L").rotate(3, expand=True, fillcolor=255).save(p, dpi=(300, 300))
    assert raster.load_image(p).skew_deg == pytest.approx(3, abs=0.3)

def test_pdf_pages_render_at_the_dpi(tmp_path):
    pdf = tmp_path / "r.pdf"; pdf.write_bytes(regulator().pdf())
    (r,) = raster.render_pdf(pdf, None, 150)
    assert r.gray.shape[1] == pytest.approx(420 / 72 * 150, abs=2)
    with pytest.raises(ToolInputError, match="no page 2"):
        raster.render_pdf(pdf, [2], 150)
```

- [-] **Step 2:** Add the three packages to `pyproject.toml`, `.venv\Scripts\python -m pip install -e .`; run the tests. Expected: FAIL (`kicad_mcp.image` missing).
- [x] **Step 3:** Implement `_deps.py` and `raster.py` with the interfaces above.
- [x] **Step 4:** Run `.venv\Scripts\python -m pytest tests/test_image_import.py -n0`. Expected: 4 passed.

### Task 3: OCR to Text

**Files:**
- Create: `src/kicad_mcp/image/ocr.py`
- Test: `tests/test_image_import.py`

**Interfaces:**
- Consumes: `Raster` (Task 2).
- Produces: `read_text(r: Raster) -> tuple[list[reader.Text], np.ndarray]` — texts in mm (y down) and a bool mask (same shape as `r.ink`) of the text boxes. Runs RapidOCR on `r.gray` and on it rotated 90° clockwise (for vertical text, `angle=90`); keeps results with score ≥ 0.6; a vertical box found in both passes is kept from the pass whose box is taller than wide in the original. `Text.size` = box height × mm_per_px / 0.72 (em from cap height, the inverse of `Frame.size`); `stops` evenly spread; `x, y` = start of the baseline (bottom-left of the box for angle 0). The engine is created once per process (`functools.cache`).

- [x] **Step 1: Write test**

```python
def test_text_is_read_in_place(tmp_path):
    r = raster.load_image(regulator_png(tmp_path))
    texts, mask = ocr.read_text(r)
    found = {t.text for t in texts}
    assert {"R1", "10K", "C1", "100nF", "U1", "LDO", "GND", "VIN", "VOUT", "ENABLE"} <= found
    vector = {t.text: t for t in reader.read(regulator_pdf_path(tmp_path))[0].texts}
    for t in texts:
        if t.text in vector:
            assert math.dist((t.x, t.y), (vector[t.text].x, vector[t.text].y)) < 1.0
    assert mask.any() and mask.shape == r.ink.shape
```

- [-] **Step 2:** Run it. Expected: FAIL (`ocr` missing).
- [x] **Step 3:** Implement `read_text`.
- [x] **Step 4:** Run it. Expected: PASS. If a single-character pin number ("1", "2") is missed, lower the score cut-off for texts of 1–3 characters to 0.4 rather than changing the test.

### Task 4: Trace strokes and assemble the Page

**Files:**
- Create: `src/kicad_mcp/image/trace.py`
- Test: `tests/test_image_import.py`

**Interfaces:**
- Consumes: `Raster`, `read_text` (Tasks 2–3).
- Produces: `strokes(ink: np.ndarray, mm_per_px: float) -> list[reader.Stroke]`:
  1. Horizontal and vertical runs: `cv2.morphologyEx(OPEN)` with 1×k and k×1 kernels, k = 1 mm in px; each connected run → one straight `Stroke` along its centre line, width = run thickness × mm_per_px.
  2. Filled blobs (junction dots, arrowheads): components of the remainder whose fill ratio in their box > 0.6 and both sides < 2 mm → closed `Stroke` of the contour, `filled=True`.
  3. The rest: `cv2.ximgproc`-free thinning (Zhang–Suen in numpy, or `cv2.ximgproc.thinning` if present), contours approximated with `cv2.approxPolyDP` (epsilon 0.15 mm) → polyline strokes; first≈last → closed; more than 6 vertices over a turn → `curved=True`.
  4. Ends within 0.3 mm of another stroke's end or of a straight run are moved onto it.
- Produces: `page_of(r: Raster) -> reader.Page`: `texts, mask = read_text(r)`; ink under `mask` erased **except** pixels belonging to runs longer than 3 mm (wires through labels); `strokes(...)`; `Page(r.number, w_mm, h_mm, strokes, texts, images=0)`.

- [x] **Step 1: Write tests**

```python
def test_lines_boxes_and_dots_are_traced():
    img = np.zeros((400, 600), bool)
    img[100:103, 50:550] = True                     # a wire
    img[200:300, 200:203] = img[200:300, 300:303] = img[200:203, 200:303] = img[297:300, 200:303] = True
    yy, xx = np.ogrid[:400, :600]; img[(yy - 101) ** 2 + (xx - 300) ** 2 <= 36] = True
    ss = trace.strokes(img, 0.1)
    assert any(s.points[0][1] == pytest.approx(10.15, abs=0.1) and s.box[2] - s.box[0] > 49 for s in ss)
    assert sum(1 for s in ss if s.filled) == 1
    assert sum(1 for s in ss if recognise.straight(s)) >= 5

def test_text_boxes_do_not_cut_wires(tmp_path):
    # "ENABLE" stands on the wire from grid x 24 to 28 at grid y 14 (grid 2.54 mm): 60.96..71.12 mm, y 35.56 mm
    page = trace.page_of(raster.load_image(regulator_png(tmp_path)))
    assert any(recognise.straight(s) and abs(s.box[1] - 35.56) < 0.3 and abs(s.box[3] - 35.56) < 0.3
               and s.box[0] < 61.5 and s.box[2] > 70.5 for s in page.strokes)

def test_the_traced_page_reads_like_the_vector_one(tmp_path):
    c = recognise.recognise(trace.page_of(raster.load_image(regulator_png(tmp_path))))
    v = recognise.recognise(reader.read(regulator_pdf_path(tmp_path))[0])
    nets = lambda c: {frozenset(p) for p in recognise.netlist([c], {id(p): p.ref for p in c.parts}).values()}
    assert {p.ref for p in c.parts} == {p.ref for p in v.parts}
    assert nets(c) == nets(v)
```

- [-] **Step 2:** Run them. Expected: FAIL (`trace` missing).
- [x] **Step 3:** Implement `strokes` and `page_of`.
- [x] **Step 4:** Run `.venv\Scripts\python -m pytest tests/test_image_import.py -n0`. Expected: all passed. `test_the_traced_page_reads_like_the_vector_one` is the acceptance test for tracing: tune tolerances in `trace.py`, not the test.

### Task 5: The AI-reading fallback as a Circuit

**Files:**
- Create: `src/kicad_mcp/image/reading.py`
- Test: `tests/test_image_import.py`

**Interfaces:**
- Produces: `SCHEMA: dict` — the JSON shape from the spec (pages → parts → ref, value, pins → number, name, net), returned to the client in `needs_reading`.
- Produces: `parse(circuit: dict | str) -> dict[int, list[dict]]` — page → parts; validates (refs non-empty strings, each pin has `number` and `net`), raising `ToolInputError` naming the first bad entry.
- Produces: `to_circuit(number: int, parts: list[dict]) -> recognise.Circuit` with `grid=2.54`, `origin=(0,0)`, page sized to fit: parts in reading order on a grid of columns 8 grid steps apart, rows by part height; each part a rectangle `Stroke` (closed) 4 steps wide, pins split left (first half) and right, 1 step apart vertically starting 1 step below the top, `Pin(at=outside end 2 steps out, inner=on the body, number, name)`; a `NetName` at every pin's `at`: kind `"power"` if `recognise.GROUND` matches or the name matches `^[+-]?\d+V\d*$|^V(CC|DD|EE|SS|BAT|IN)` (case-insensitive), else `"label"`, angle 180 on the left side, 0 on the right; `kind="R"/"C"/"L"` from the ref prefix else `"box"`. A part with no pins goes in `warnings` as `{"kind": "no_pins", "ref": ...}` and is still placed.
- Produces: `expected_nets(parts_by_page: dict[int, list[dict]]) -> dict[str, set[tuple[str, str]]]` — net name → {(ref, number)} straight from the JSON, the truth the written project is checked against.

- [x] **Step 1: Write tests**

```python
READING = {"pages": [{"page": 1, "parts": [
    {"ref": "R1", "value": "10K", "pins": [{"number": "1", "net": "VIN"}, {"number": "2", "net": "N1"}]},
    {"ref": "C1", "value": "100nF", "pins": [{"number": "1", "net": "N1"}, {"number": "2", "net": "GND"}]},
    {"ref": "U1", "value": "LDO", "pins": [{"number": "1", "name": "IN", "net": "N1"},
                                           {"number": "3", "name": "OUT", "net": "VOUT"}]}]}]}

def test_a_reading_becomes_a_circuit_with_its_nets():
    pages = reading.parse(READING)
    c = reading.to_circuit(1, pages[1])
    got = recognise.netlist([c], {id(p): p.ref for p in c.parts})
    assert {k: v for k, v in got.items()} == reading.expected_nets(pages)
    assert {n.name for n in c.names if n.kind == "power"} == {"VIN", "GND"}

def test_reading_with_odd_parts():
    pages = reading.parse({"pages": [{"page": 1, "parts": [{"ref": "TP1", "pins": []},
                                                            {"ref": "J1", "pins": [{"number": "1", "net": "LONELY"}]}]}]})
    c = reading.to_circuit(1, pages[1])
    assert any(w["kind"] == "no_pins" for w in c.warnings)
    assert reading.expected_nets(pages) == {"LONELY": {("J1", "1")}}

def test_a_bad_reading_is_refused():
    with pytest.raises(ToolInputError, match="net"):
        reading.parse({"pages": [{"page": 1, "parts": [{"ref": "R1", "pins": [{"number": "1"}]}]}]})
```

- [-] **Step 2:** Run them. Expected: FAIL (`reading` missing).
- [x] **Step 3:** Implement `reading.py`.
- [x] **Step 4:** Run them. Expected: PASS.

### Task 6: Importers and tools

**Files:**
- Create: `src/kicad_mcp/image/importer.py`
- Modify: `src/kicad_mcp/server.py` (two tools after `import_pdf`, ~line 1487; `from .image import importer as _image_importer` beside `_pdf_importer`)
- Modify: `README.md` (tool list: one line each, under `import_pdf`)
- Test: `tests/test_image_import.py`

**Interfaces:**
- Consumes: `out_dir`, `write_project` (Task 1); `load_image`, `render_pdf` (Task 2); `page_of` (Task 4); `parse`, `to_circuit`, `expected_nets`, `SCHEMA` (Task 5).
- Produces: `convert_image(install, source, output_dir=None, project_name=None, overwrite=False, net_scope="global", circuit=None) -> dict | list` — accepts `.png .jpg .jpeg .bmp .tif .tiff .webp`, else `ToolInputError`.
- Produces: `convert_pdf_image(install, source, output_dir=None, project_name=None, overwrite=False, pages=None, net_scope="global", dpi=300, circuit=None) -> dict | list` — a page whose `reader.read` page has vector strokes and no images is listed in `pages_skipped` with `"vector: use import_pdf"`.
- Both: for each page, if `circuit` covers it → `to_circuit`; else `recognise.recognise(page_of(raster))`, and a page goes to `needs` when that raises `NotASchematic` or no net of its `recognise.netlist` has pins of two different parts. If `needs` is non-empty, nothing is written: return `[{"needs_reading": {"pages": [...], "schema": SCHEMA, "how": "Read each page image and call this tool again with the same arguments and circuit=<filled schema>."}, "pages_traced": [...]}, *Image(png)]`, images downscaled to ≤ 2000 px. Otherwise `write_project(..., extra={"reading": "trace" | "ai" | "mixed", "skew_deg": {...}}, expected=<netlist of traced pages ∪ expected_nets of AI pages>)`.
- Tools: `import_image(source, output_dir=None, project_name=None, overwrite=False, net_scope="global", circuit: dict | None = None) -> dict | list[dict | Image]` and `import_pdf_image(source, output_dir=None, project_name=None, overwrite=False, pages=None, net_scope="global", dpi=300, circuit: dict | None = None)`, `@mcp.tool(annotations=EDIT) @tool_result`, docstrings in `import_pdf`'s style stating: what is accepted, trace then fallback, the two-call flow, `reading`, and that `aligned` for AI pages checks the writing against the `circuit` given.

- [x] **Step 1: Write tests**

```python
def test_tools_are_registered():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert {"import_image", "import_pdf_image"} <= set(tools)
    assert tools["import_image"].annotations.read_only_hint is False

def test_an_unreadable_picture_asks_for_a_reading(tmp_path):
    p = tmp_path / "photo.png"; Image.fromarray(np.random.default_rng(0).integers(0, 255, (300, 400), np.uint8)).save(p)
    out = importer.convert_image(None, p, tmp_path / "out")
    assert isinstance(out, list) and out[0]["needs_reading"]["pages"] == [1]
    assert not (tmp_path / "out").exists()

def test_page_image_is_downscaled(tmp_path):
    p = tmp_path / "big.png"; Image.new("L", (6000, 4000), 255).save(p)
    out = importer.convert_image(None, p, tmp_path / "out")
    w, h = Image.open(io.BytesIO(out[1].data)).size
    assert max(w, h) == 2000

def test_wrong_extension_is_refused(tmp_path):
    p = tmp_path / "x.gif"; p.write_bytes(b"GIF89a")
    with pytest.raises(ToolInputError):
        importer.convert_image(None, p)

@pytest.mark.slow
def test_a_picture_imports_like_the_pdf(install, tmp_path):
    report = importer.convert_image(install, regulator_png(tmp_path), tmp_path / "img")
    assert report["aligned"] and report["reading"] == "trace" and report["components"] == 3

@pytest.mark.slow
def test_a_scanned_pdf_imports(install, tmp_path):
    scan = tmp_path / "scan.pdf"; Image.open(regulator_png(tmp_path)).convert("RGB").save(scan, resolution=300)
    report = importer.convert_pdf_image(install, scan, tmp_path / "out")
    assert report["aligned"] and report["components"] == 3

@pytest.mark.slow
def test_a_reading_writes_a_project(install, tmp_path):
    p = tmp_path / "blank.png"; Image.new("L", (800, 600), 255).save(p)
    report = importer.convert_image(install, p, tmp_path / "out", circuit=READING)
    assert report["reading"] == "ai" and report["aligned"], report["netlist_check"]
```

- [-] **Step 2:** Run `.venv\Scripts\python -m pytest tests/test_image_import.py -n0 -m ""`. Expected: the new tests FAIL.
- [x] **Step 3:** Implement `importer.py`, the two tools and the README lines.
- [x] **Step 4:** Run `.venv\Scripts\python -m pytest tests/test_image_import.py tests/test_pdf_import.py -n0 -m ""`. Expected: all passed (KiCad-dependent ones skip only if KiCad is absent).
- [x] **Step 5:** Run the full default suite `.venv\Scripts\python -m pytest`. Expected: no new failures against `main`.
