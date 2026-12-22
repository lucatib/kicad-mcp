"""import_image and import_pdf_image: a schematic picture or scanned PDF to a KiCad project.

The pictures here are the vector test drawing of test_pdf_import, rendered to
pixels, so what the tracer reads can be held against what import_pdf reads from
the same drawing.
"""

from __future__ import annotations

import asyncio
import io
import math
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageOps

from kicad_mcp.errors import ToolInputError
from kicad_mcp import server
from kicad_mcp.image import importer, ocr, raster, reading, trace
from kicad_mcp.pdf import reader, recognise
from test_pdf_import import install, regulator  # noqa: F401 - install is a fixture


def regulator_pdf_path(tmp_path: Path) -> Path:
    path = tmp_path / "regulator.pdf"
    path.write_bytes(regulator().pdf())
    return path


def regulator_png(tmp_path: Path, dpi: int = 300) -> Path:
    import pypdfium2
    doc = pypdfium2.PdfDocument(regulator_pdf_path(tmp_path))
    img = doc[0].render(scale=dpi / 72, grayscale=True).to_pil().convert("L")
    doc.close()
    path = tmp_path / "regulator.png"
    img.save(path, dpi=(dpi, dpi))
    return path


# --- raster -------------------------------------------------------------------------


def test_image_dpi_sets_the_scale(tmp_path):
    r = raster.load_image(regulator_png(tmp_path, dpi=200))
    assert r.mm_per_px == pytest.approx(25.4 / 200, rel=1e-3)
    assert r.ink.dtype == bool and 0.001 < r.ink.mean() < 0.2


def test_white_on_black_is_inverted(tmp_path):
    p = regulator_png(tmp_path)
    ImageOps.invert(Image.open(p).convert("L")).save(p, dpi=(300, 300))
    assert 0.001 < raster.load_image(p).ink.mean() < 0.2


def test_a_tilted_scan_is_straightened(tmp_path):
    p = regulator_png(tmp_path)
    Image.open(p).convert("L").rotate(3, expand=True, fillcolor=255).save(p, dpi=(300, 300))
    assert raster.load_image(p).skew_deg == pytest.approx(3, abs=0.3)


def test_pdf_pages_render_at_the_dpi(tmp_path):
    pdf = regulator_pdf_path(tmp_path)
    (r,) = raster.render_pdf(pdf, None, 150)
    assert r.gray.shape[1] == pytest.approx(420 / 72 * 150, abs=2)
    with pytest.raises(ToolInputError, match="no page 2"):
        raster.render_pdf(pdf, [2], 150)


# --- text ---------------------------------------------------------------------------


def test_text_is_read_in_place(tmp_path):
    r = raster.load_image(regulator_png(tmp_path))
    texts, mask = ocr.read_text(r)
    found = {t.text for t in texts}
    # "100nF" is left out: the drawing runs the ENABLE wire through the middle of it
    assert {"R1", "10K", "C1", "U1", "LDO", "GND", "VIN", "VOUT", "ENABLE", "1", "2", "3", "4"} <= found, found
    vector = {t.text: t for t in reader.read(regulator_pdf_path(tmp_path))[0].texts}
    for t in texts:
        if t.text in vector:
            assert math.dist((t.x, t.y), (vector[t.text].x, vector[t.text].y)) < 1.0, t
    assert mask.any() and mask.shape == r.ink.shape


# --- strokes ------------------------------------------------------------------------


def _covered(strokes, y, x0, x1, tol=0.3):
    """Level strokes on y cover x0..x1 without a gap."""
    spans = sorted((min(s.points[0][0], s.points[-1][0]), max(s.points[0][0], s.points[-1][0]))
                   for s in strokes if recognise.straight(s) and len(s.points) == 2 and not s.filled
                   and abs(s.points[0][1] - y) < tol and abs(s.points[-1][1] - y) < tol)
    reach = x0
    for a, b in spans:
        if a <= reach + 0.05:
            reach = max(reach, b)
    return reach >= x1


def test_lines_boxes_and_dots_are_traced():
    img = np.zeros((400, 600), bool)
    img[100:103, 50:550] = True                     # a wire
    img[200:300, 200:203] = img[200:300, 300:303] = img[200:203, 200:303] = img[297:300, 200:303] = True
    yy, xx = np.ogrid[:400, :600]
    img[(yy - 101) ** 2 + (xx - 300) ** 2 <= 36] = True
    ss = trace.strokes(img, 0.1)
    assert _covered(ss, 10.15, 5.5, 54.5)          # in pieces: cut at the dot and at grid steps
    assert sum(1 for s in ss if s.filled) == 1
    assert sum(1 for s in ss if recognise.is_rect(s)) == 1      # the box, closed, as a symbol body is drawn


def test_text_boxes_do_not_cut_wires(tmp_path):
    # "ENABLE" stands on the wire from grid x 24 to 28 at grid y 14 (grid 2.54 mm): 60.96..71.12 mm, y 35.56 mm
    page = trace.page_of(raster.load_image(regulator_png(tmp_path)))
    assert _covered(page.strokes, 35.56, 61.5, 70.5)


def _nets(c):
    return {frozenset(p) for p in recognise.netlist([c], {id(p): p.ref for p in c.parts}).values()}


def test_the_traced_page_reads_like_the_vector_one(tmp_path):
    c = recognise.recognise(trace.page_of(raster.load_image(regulator_png(tmp_path))))
    v = recognise.recognise(reader.read(regulator_pdf_path(tmp_path))[0])
    assert {p.ref for p in c.parts} == {p.ref for p in v.parts}
    assert _nets(c) == _nets(v)


def test_a_slanted_cross_is_two_strokes():
    yy, xx = np.mgrid[:200, :200]
    near = (np.abs(xx - 100) <= 40) & (np.abs(yy - 100) <= 40)
    # an X of lines 3 px thick across, with a level line ending at its centre (a no-connect on a pin)
    img = near & ((np.abs((yy - 100) - (xx - 100)) / math.sqrt(2) <= 1.5) |
                  (np.abs((yy - 100) + (xx - 100)) / math.sqrt(2) <= 1.5))
    img[99:101, 20:101] = True
    slanted = [s for s in trace.strokes(img, 0.1) if not recognise.straight(s)]
    assert len(slanted) == 2
    for s in slanted:
        (x0, y0), (x1, y1) = s.points[0], s.points[-1]
        assert math.hypot(x1 - x0, y1 - y0) > 0.8 * math.hypot(8, 8)


# --- the AI's reading ---------------------------------------------------------------

READING = {"pages": [{"page": 1, "parts": [
    {"ref": "R1", "value": "10K", "pins": [{"number": "1", "net": "VIN"}, {"number": "2", "net": "N1"}]},
    {"ref": "C1", "value": "100nF", "pins": [{"number": "1", "net": "N1"}, {"number": "2", "net": "GND"}]},
    {"ref": "U1", "value": "LDO", "pins": [{"number": "1", "name": "IN", "net": "N1"},
                                           {"number": "3", "name": "OUT", "net": "VOUT"}]}]}]}


def test_a_reading_becomes_a_circuit_with_its_nets():
    pages = reading.parse(READING)
    c = reading.to_circuit(1, pages[1])
    got = recognise.netlist([c], {id(p): p.ref for p in c.parts})
    assert got == reading.expected_nets(pages)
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


def test_page_scope_keeps_labels_to_their_page():
    two = {"pages": [{"page": 1, "parts": [{"ref": "R1", "pins": [{"number": "1", "net": "SIG"}, {"number": "2", "net": "GND"}]}]},
                     {"page": 2, "parts": [{"ref": "R2", "pins": [{"number": "1", "net": "SIG"}, {"number": "2", "net": "GND"}]}]}]}
    pages = reading.parse(two)
    nets = reading.expected_nets(pages, "page")
    assert {frozenset(v) for v in nets.values()} == {frozenset({("R1", "1")}), frozenset({("R2", "1")}),
                                                      frozenset({("R1", "2"), ("R2", "2")})}
    assert {frozenset(v) for v in reading.expected_nets(pages).values()} == {
        frozenset({("R1", "1"), ("R2", "1")}), frozenset({("R1", "2"), ("R2", "2")})}


# --- the tools ----------------------------------------------------------------------


def test_tools_are_registered():
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert {"import_image", "import_pdf_image"} <= set(tools)
    assert tools["import_image"].annotations.read_only_hint is False
    assert tools["import_pdf_image"].annotations.read_only_hint is False


def test_an_unreadable_picture_asks_for_a_reading(tmp_path):
    p = tmp_path / "photo.png"
    Image.fromarray(np.random.default_rng(0).integers(0, 255, (300, 400), np.uint8)).save(p)
    out = importer.convert_image(None, p, tmp_path / "out")
    assert isinstance(out, list) and out[0]["needs_reading"]["pages"] == [1]
    assert out[0]["needs_reading"]["schema"] == reading.SCHEMA
    assert not (tmp_path / "out").exists()


def test_page_image_is_downscaled(tmp_path):
    p = tmp_path / "big.png"
    Image.new("L", (6000, 4000), 255).save(p)
    out = importer.convert_image(None, p, tmp_path / "out")
    w, h = Image.open(io.BytesIO(out[1].data)).size
    assert max(w, h) == 2000


def test_wrong_extension_is_refused(tmp_path):
    p = tmp_path / "x.gif"
    p.write_bytes(b"GIF89a")
    with pytest.raises(ToolInputError):
        importer.convert_image(None, p)


def test_a_vector_page_is_sent_to_import_pdf(tmp_path):
    with pytest.raises(ToolInputError, match="import_pdf"):
        importer.convert_pdf_image(None, regulator_pdf_path(tmp_path), tmp_path / "out")


def test_a_page_whose_text_was_plotted_as_strokes_is_read_by_ocr(tmp_path, monkeypatch):
    """P-CAD plots letters as lines: import_pdf finds no words there and sends it here, which must not send it back."""
    from kicad_mcp.pdf import importer as pdf_importer
    from kicad_mcp.pdf import reader
    path = regulator_pdf_path(tmp_path)
    page = reader.read(path)[0]
    page.texts = []
    monkeypatch.setattr(reader, "read", lambda *a, **k: [page])
    with pytest.raises(ToolInputError, match="OCR") as e:
        pdf_importer.convert(None, path, tmp_path / "a", mode="new")
    assert "import_pdf_image" in str(e.value)
    monkeypatch.setattr(importer, "_convert", lambda install, src, where, rasters, *a: [r.number for r in rasters])
    assert importer.convert_pdf_image(None, path, tmp_path / "b", mode="new") == [1]


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_a_picture_imports_like_the_pdf(install, tmp_path):
    report = importer.convert_image(install, regulator_png(tmp_path), tmp_path / "img")
    assert report["aligned"], report["netlist_check"]
    assert report["reading"] == "trace" and report["components"] == 3


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_a_scanned_pdf_imports(install, tmp_path):
    scan = tmp_path / "scan.pdf"
    Image.open(regulator_png(tmp_path)).convert("RGB").save(scan, resolution=300)
    report = importer.convert_pdf_image(install, scan, tmp_path / "out")
    assert report["aligned"], report["netlist_check"]
    assert report["components"] == 3


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_a_reading_writes_a_project(install, tmp_path):
    p = tmp_path / "blank.png"
    Image.new("L", (800, 600), 255).save(p)
    report = importer.convert_image(install, p, tmp_path / "out", circuit=READING)
    assert report["reading"] == "ai" and report["aligned"], report["netlist_check"]
    assert report["components"] == 3


def test_noise_is_traced_quickly():
    import time
    rng = np.random.default_rng(0)
    r = raster.prepare(rng.integers(0, 255, (300, 400), np.uint8), 1, 25.4 / 300)
    start = time.perf_counter()
    trace.strokes(r.ink, r.mm_per_px)
    sparse = rng.random((600, 800)) < 0.08               # scattered specks, under the ink limit
    trace.strokes(sparse, 25.4 / 300)
    assert time.perf_counter() - start < 10


# --- final review fixes ------------------------------------------------------------------

def test_image_packages_are_an_extra():
    import tomllib
    meta = tomllib.loads((Path(__file__).resolve().parents[1] / "pyproject.toml").read_text(encoding="utf-8"))
    core = " ".join(meta["project"]["dependencies"])
    assert "rapidocr" not in core and "opencv" not in core and "pypdfium2" not in core
    extra = " ".join(meta["project"]["optional-dependencies"]["image"])
    assert "rapidocr" in extra and "opencv-python==" in extra and "opencv-python-headless" not in extra \
        and "pypdfium2==" in extra


def test_a_missing_package_names_the_extra():
    from kicad_mcp.image._deps import need
    with pytest.raises(ToolInputError) as exc:
        need("no_such_module_xyz", "no-such-package")
    assert "kicad-mcp[image]" in exc.value.remedy


def test_a_decompression_bomb_is_refused(tmp_path, monkeypatch):
    p = tmp_path / "big.png"
    Image.new("L", (200, 200), 255).save(p)
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 1000)
    with pytest.raises(ToolInputError, match="too large"):
        raster.load_image(p)


def test_a_huge_pdf_render_is_capped(tmp_path):
    p = tmp_path / "a0.pdf"
    Image.new("L", (100, 70), 255).save(p, resolution=2.13)       # a page about A0 in size
    r = raster.render_pdf(p, None, 1200)[0]
    assert r.gray.size <= raster.MAX_PIXELS
    assert r.mm_per_px > 25.4 / 1200


def test_the_traced_report_says_how_sure(tmp_path, install):
    rep = importer.convert_image(install, regulator_png(tmp_path), tmp_path / "out")
    assert rep["trace_check"] == [{"page": 1, "parts": 3, "with_designator": 3, "designators_unplaced": [],
                                   "crossings_checked": 0, "crossings_unsure": [], "dangling_ends": []}]
    assert isinstance(rep["ocr_unsure"], list)


def test_dpi_can_be_given(tmp_path, install):
    png = regulator_png(tmp_path)
    Image.open(png).save(png, dpi=(96, 96))                     # a screenshot's tag, not the real scale
    rep = importer.convert_image(install, png, tmp_path / "out", dpi=300)
    assert not isinstance(rep, list) and rep["components"] == 3 and rep["dpi"] == 300


@pytest.fixture(scope="module")
def amplikt88_pngs(install, tmp_path_factory):
    """The KiCad project in fixtures, plotted by kicad-cli and rendered as scans are: real drawings."""
    import pypdfium2

    from kicad_mcp import cli
    d = tmp_path_factory.mktemp("amplikt88")
    pdf = d / "amplikt88.pdf"
    sch = Path(__file__).parent / "fixtures" / "amplikt88" / "amplikt88.kicad_sch"
    cli.run_cli(install, ["sch", "export", "pdf", "--black-and-white", "-o", str(pdf), str(sch)])
    out = {}
    doc = pypdfium2.PdfDocument(pdf)
    for k in range(len(doc)):
        for dpi in (200, 300):
            png = d / f"p{k + 1}_{dpi}.png"
            doc[k].render(scale=dpi / 72, grayscale=True).to_pil().save(png, dpi=(dpi, dpi))
            out[(k + 1, dpi)] = png
    doc.close()
    return out


@pytest.mark.slow
@pytest.mark.parametrize("page,dpi", [(1, 200), (1, 300), (2, 200), (2, 300)])
def test_a_poor_trace_is_not_written(install, amplikt88_pngs, tmp_path, page, dpi):
    rep = importer.convert_image(install, amplikt88_pngs[(page, dpi)], tmp_path / "out")
    assert isinstance(rep, list) and rep[0]["needs_reading"]["pages"] == [1], rep if isinstance(rep, dict) else ""
    assert rep[0]["trace_check"][0]["designators_unplaced"]
    assert not (tmp_path / "out").exists()


def test_a_dense_page_is_not_quadratic(monkeypatch):
    """Snapping an end looks at the lines near it, not at every line on the page."""
    import cv2
    rng = np.random.default_rng(1)
    img = np.zeros((2500, 3500), np.uint8)
    for _ in range(1500):
        x, y = int(rng.integers(50, 3400) // 30 * 30), int(rng.integers(50, 2400) // 30 * 30)
        cv2.line(img, (x, y), (x + 90, y) if rng.random() < .5 else (x, y + 90), 1, 3)
    for _ in range(400):
        x, y = int(rng.integers(50, 3400)), int(rng.integers(50, 2400))
        cv2.line(img, (x, y), (x + 40, y + 25), 1, 3)
    calls = {"n": 0}
    real = trace._nearest

    def counted(*a):
        calls["n"] += 1
        return real(*a)

    monkeypatch.setattr(trace, "_nearest", counted)
    ss = trace.strokes(img.astype(bool), 25.4 / 300)
    assert len(ss) > 1000
    assert calls["n"] < 100_000


@pytest.fixture(scope="module")
def crossing_renders(tmp_path_factory):
    import pypdfium2

    from test_pdf_import import crossings
    d = tmp_path_factory.mktemp("cross")
    pdf = d / "cross.pdf"
    pdf.write_bytes(crossings().pdf())
    doc = pypdfium2.PdfDocument(pdf)
    out = {}
    for real in (100, 150, 200, 300, 600):
        img = doc[0].render(scale=real / 72, grayscale=True).to_pil()
        for tag in (real, 96, None):
            png = d / f"c_{real}_{tag}.png"
            img.save(png, dpi=(tag, tag)) if tag else img.save(png)
            out[(real, tag)] = png
    doc.close()
    return out


@pytest.mark.slow  # OCR and tracing of 15 pictures
@pytest.mark.parametrize("real", [100, 150, 200, 300, 600])
@pytest.mark.parametrize("tag", ["real", 96, None])
def test_connections_are_right_or_the_page_is_not_written(crossing_renders, real, tag):
    """A wrong connection is worse than none: what is written joins exactly what the drawing joins."""
    from test_pdf_import import CROSSING_NETS, joined
    r = raster.load_image(crossing_renders[(real, real if tag == "real" else tag)])
    try:
        c = recognise.recognise(trace.page_of(r))
    except recognise.NotASchematic:
        return
    if importer._accepted(c, r):
        assert joined(c) == CROSSING_NETS


def _dense_guo_hall(mask):
    """Guo-Hall thinning over the whole picture at once: what trace._thin must give, faster."""
    img = np.pad(mask.astype(bool), 1)
    while True:
        changed = False
        for step in (0, 1):
            p2, p3, p4 = img[:-2, 1:-1], img[:-2, 2:], img[1:-1, 2:]
            p5, p6, p7 = img[2:, 2:], img[2:, 1:-1], img[2:, :-2]
            p8, p9 = img[1:-1, :-2], img[:-2, :-2]
            c = ((~p2 & (p3 | p4)).astype(np.uint8) + (~p4 & (p5 | p6)) + (~p6 & (p7 | p8)) + (~p8 & (p9 | p2)))
            n = np.minimum((p9 | p2).astype(np.uint8) + (p3 | p4) + (p5 | p6) + (p7 | p8),
                           (p2 | p3).astype(np.uint8) + (p4 | p5) + (p6 | p7) + (p8 | p9))
            m = ((p6 | p7 | ~p9) & p8) if step == 0 else ((p2 | p3 | ~p5) & p4)
            centre = img[1:-1, 1:-1]
            gone = centre & (c == 1) & (n >= 2) & (n <= 3) & ~m
            if gone.any():
                centre[gone] = False
                changed = True
        if not changed:
            return img[1:-1, 1:-1].copy()


def test_thinning_only_inked_pixels_gives_the_same_lines():
    import cv2
    rng = np.random.default_rng(0)
    for _ in range(150):
        h, w = (int(v) for v in rng.integers(5, 80, 2))
        m = np.zeros((h, w), np.uint8)
        for _ in range(int(rng.integers(1, 8))):
            a = (int(rng.integers(0, w)), int(rng.integers(0, h)))
            b = (int(rng.integers(0, w)), int(rng.integers(0, h)))
            cv2.line(m, a, b, 1, int(rng.integers(1, 9)))
        if rng.random() < 0.3:
            m |= (rng.random((h, w)) < 0.3).astype(np.uint8)
        assert (trace._thin(m.astype(bool)) == _dense_guo_hall(m.astype(bool))).all()


def test_segment_index_never_leaves_out_a_near_segment():
    rng = np.random.default_rng(2)
    segs = [((float(a), float(b)), (float(c), float(d))) for a, b, c, d in rng.uniform(0, 50, (300, 4))]
    segs += [((5.0, 5.0), (5.0, 5.0)), ((10.0, 3.0), (20.0, 3.0))]      # a point, and a level line
    index = recognise.SegIndex(segs)
    for p in [tuple(map(float, q)) for q in rng.uniform(-5, 55, (300, 2))] + [(15.0, 3.0), (5.0, 5.0)]:
        for tol in (0.01, 0.5, 3.0):
            near = set(index.near(p, tol))
            assert {s for s in segs if recognise.seg_dist(p, *s) < tol} <= near


def test_loose_characters_join_their_own_line_whatever_lies_between(monkeypatch):
    """Two characters of one word stay one word when a character of another line falls between them in x."""
    import cv2
    glyphs = np.zeros((200, 200), bool)
    for x0, y0 in ((40, 20), (52, 20), (44, 120)):        # "AB" on one line; another line's character between
        glyphs[y0:y0 + 12, x0:x0 + 8] = True
        glyphs[y0 + 2:y0 + 10, x0 + 2:x0 + 6] = False      # a hollow letter, not a filled dot
    read = []
    monkeypatch.setattr(ocr, "_recognise", lambda crops: [read.append(c.shape) or ("AB", 0.99) for c in crops])
    found = ocr._lone_in(np.full((200, 200), 255, np.uint8), glyphs, np.zeros((200, 200), bool), [], 12.0, cv2, 2)
    assert [box for _, box, _ in found] == [(40, 20, 60, 32)]


def test_a_word_running_up_the_page_is_read_turned(monkeypatch):
    """Loose ink standing as a word running up the page is read on the picture turned, at angle 90."""
    import cv2
    h, w = 300, 300
    gray = np.full((h, w), 255, np.uint8)
    for y0 in (150, 162):                                  # two letters stacked, a designator beside an upright part
        gray[y0:y0 + 8, 100:112] = 0
        gray[y0 + 2:y0 + 6, 102:110] = 255
    ink = gray < 128
    r = raster.Raster(1, gray, ink, 25.4 / 300)
    monkeypatch.setattr(ocr, "_recognise", lambda crops: [("R2", 0.99) for _ in crops])
    words = [("word", 0, (10, 10, 60, 22))]                # sets the character height: 12 px
    out = ocr._lone_glyphs(r, ink, np.zeros_like(ink), words, cv2)
    assert [(t, a) for t, a, _ in out] == [("R2", 90)]
    x0, y0, x1, y1 = out[0][2]
    assert (x0, x1) == (100, 112) and 148 <= y0 and y1 <= 172
