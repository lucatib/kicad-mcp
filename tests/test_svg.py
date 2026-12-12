"""SVG plots become PNGs without any program beside the Python packages.

KiCad's Python on Windows has wxPython without its SVG module, and
rsvg-convert is rarely installed there: the revision diff lost its pictures
and the assembly PDFs failed.
"""

from __future__ import annotations

import sys

import pytest
from PIL import Image

from kicad_mcp import assembly_doc, revdiff, svg
from kicad_mcp.errors import ToolInputError

# A 40 x 20 mm page, as KiCad plots it, with a black square at (10, 5)-(15, 10).
PAGE = ('<?xml version="1.0" standalone="no"?>\n'
        '<svg xmlns="http://www.w3.org/2000/svg" version="1.1"\n'
        '  width="40.0000mm" height="20.0000mm" viewBox="0.0000 0.0000 40.0000 20.0000">\n'
        '<rect x="10" y="5" width="5" height="5" fill="#000000"/></svg>\n')


@pytest.fixture
def page(tmp_path, monkeypatch):
    monkeypatch.setattr(svg.shutil, "which", lambda name: None)
    p = tmp_path / "plot è.svg"
    p.write_text(PAGE, encoding="utf-8")
    return p


def _ink(png):
    return Image.open(png).convert("RGBA").getchannel("A").getbbox()


def test_a_page_is_drawn_at_the_dpi_asked(page, tmp_path):
    svg.to_png(page, tmp_path / "o.png", dpi=254)
    assert Image.open(tmp_path / "o.png").size == (400, 200)
    assert _ink(tmp_path / "o.png") == (100, 50, 150, 100)


def test_a_page_is_drawn_at_the_width_asked(page, tmp_path):
    svg.to_png(page, tmp_path / "o.png", width_px=800)
    assert Image.open(tmp_path / "o.png").size == (800, 400)
    assert _ink(tmp_path / "o.png") == (200, 100, 300, 200)


def test_a_crop_keeps_its_window_of_the_page(page, tmp_path):
    svg.to_png(page, tmp_path / "o.png", dpi=254, crop_mm=(8, 4, 18, 12))
    assert Image.open(tmp_path / "o.png").size == (100, 80)
    assert _ink(tmp_path / "o.png") == (20, 10, 70, 60)


def test_a_crop_can_reach_outside_the_page(page, tmp_path):
    svg.to_png(page, tmp_path / "o.png", dpi=254, crop_mm=(-2, -2, 18, 12))
    assert Image.open(tmp_path / "o.png").size == (200, 140)
    assert _ink(tmp_path / "o.png") == (120, 70, 170, 120)


def test_the_assembly_pages_use_it(page, tmp_path):
    im = assembly_doc.rasterise(page, tmp_path / "o.png", width_px=400)
    assert im.mode == "RGBA" and im.size == (400, 200)


def test_a_missing_package_says_how_to_install_it(page, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "resvg_py", None)
    with pytest.raises(ToolInputError) as err:
        svg.to_png(page, tmp_path / "o.png", dpi=254)
    assert "pip install" in err.value.remedy


def test_a_file_that_is_no_svg_is_an_error(page, tmp_path):
    page.write_text("not an svg", encoding="utf-8")
    with pytest.raises(ToolInputError, match="plot è.svg"):
        svg.to_png(page, tmp_path / "o.png", dpi=254)


def test_the_diff_says_why_it_has_no_pictures(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise ToolInputError("No SVG renderer.")
    monkeypatch.setattr(revdiff.svg, "to_png", fail)
    monkeypatch.setattr(revdiff.fab, "export_pcb", lambda *a, **k: {"ok": True})
    out = revdiff.board_visual(None, tmp_path / "a", tmp_path / "b", tmp_path, [0, 0, 10, 10])
    assert out == {"skipped": "No SVG renderer."}
