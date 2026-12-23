"""PDF schematics whose lettering is plotted as short lines, and which mark the tip of every pin.

The test has a small line font of its own and stands in for OCR by comparing pictures, so what is checked is
everything around OCR: letters into words, the words' strokes out of the drawing, and the circuit that is left.
"""

from __future__ import annotations

import math

import numpy as np
import pytest

from kicad_mcp.errors import ToolInputError
from kicad_mcp.pdf import importer, marked, plotted, reader, recognise
from kicad_mcp.pdf.reader import Page, Stroke, Text

cv2 = pytest.importorskip("cv2")

# each letter in a cell 4 wide and 6 tall, y up: lines as lists of points
FONT = {
    "A": [[(0, 0), (2, 6), (4, 0)], [(1, 3), (3, 3)]], "C": [[(4, 5), (3, 6), (1, 6), (0, 5), (0, 1), (1, 0), (3, 0), (4, 1)]],
    "D": [[(0, 0), (0, 6), (3, 6), (4, 4), (4, 2), (3, 0), (0, 0)]], "E": [[(4, 0), (0, 0), (0, 6), (4, 6)], [(0, 3), (3, 3)]],
    "K": [[(0, 0), (0, 6)], [(4, 6), (0, 3), (4, 0)]], "N": [[(0, 0), (0, 6), (4, 0), (4, 6)]],
    "P": [[(0, 0), (0, 6), (4, 6), (4, 3), (0, 3)]], "R": [[(0, 0), (0, 6), (4, 6), (4, 3), (0, 3)], [(2, 3), (4, 0)]],
    "T": [[(0, 6), (4, 6)], [(2, 6), (2, 0)]], "U": [[(0, 6), (0, 1), (1, 0), (3, 0), (4, 1), (4, 6)]],
    "V": [[(0, 6), (2, 0), (4, 6)]], "1": [[(2, 0), (2, 6)]], "2": [[(0, 5), (1, 6), (3, 6), (4, 5), (0, 0), (4, 0)]],
    "3": [[(0, 6), (4, 6), (2, 3.5), (4, 2), (3, 0), (0, 0)]], "4": [[(3, 0), (3, 6), (0, 2), (4, 2)]],
    "7": [[(0, 6), (4, 6), (1, 0)]],
}
SIZE = 0.3          # mm to a cell: capitals 1.8 mm tall


def _write(text: str, x: float, y: float, angle: int = 0) -> list[Stroke]:
    """The strokes of `text` from the baseline start (x, y), y down as on a page."""
    out = []
    for i, ch in enumerate(text):
        for line in FONT.get(ch, []):
            pts = [((i * 6 + u) * SIZE, -v * SIZE) for u, v in line]
            if angle == 90:
                pts = [(v, -u) for u, v in pts]
            out.append(Stroke([(round(x + u, 4), round(y + v, 4)) for u, v in pts], 0.1))
    return out


def _reader(*words: str):
    """OCR that knows these words by their looks."""
    known = []
    for word in words:
        strokes = _write(word, 0, 0)
        glyphs = plotted._letters(strokes, plotted.BIG, set())
        glyphs.sort(key=lambda g: g.box[0])
        known.append((word, plotted.picture(strokes, glyphs, plotted.Word(glyphs, 0, 6 * SIZE, 0.0))))

    def read(images):
        out = []
        for img in images:
            same = [(np.abs(img.astype(int) - k).mean(), w) for w, k in known if k.shape == img.shape]
            out.append((min(same)[1], 0.99) if same and min(same)[0] < 12 else ("", 0.0))
        return out
    return read


def _dot(x, y, r=0.3) -> Stroke:
    pts = [(x + r * math.cos(a * math.pi / 8), y + r * math.sin(a * math.pi / 8)) for a in range(16)]
    return Stroke(pts + pts[:1], filled=True, stroked=False)


def _cross(x, y, one_line: bool, r=0.4) -> list[Stroke]:
    arms = [(x + u * r, y + v * r) for u, v in ((1, 1), (-1, 1), (-1, -1), (1, -1))]
    if one_line:
        return [Stroke([p for arm in arms for p in ((x, y), arm)] + [(x, y)])]
    return [Stroke([arms[0], arms[2]]), Stroke([arms[1], arms[3]])]


def _box(x0, y0, x1, y1) -> Stroke:
    return Stroke([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)])


WORDS = ("U1", "R1", "R2", "2K7", "4K3", "VCC", "NET", "TANK", "DATA", "PEN", "CC1", "1", "2", "3", "4")


def _drawing(mark) -> Page:
    """U1 with four pins, R1 and R2 in a row on one of them, a ring of wire, a ground; on no grid at all."""
    s: list[Stroke] = [_box(40, 30, 60, 60)]
    tips = []

    def pin(x, y, x2, y2):
        s.append(Stroke([(x, y), (x2, y2)]))
        tips.append((x, y))

    pin(35.1, 35.03, 40, 35.03)                                # U1's pins: 1, 2 left; 3, 4 right
    pin(35.1, 51.4, 40, 51.4)
    pin(64.9, 35.07, 60, 35.07)
    pin(64.9, 51.37, 60, 51.37)
    for x in (80.33, 101.9):                                   # two resistors
        s.append(_box(x, 34, x + 6, 36.1))
        pin(x - 2.5, 35.07, x, 35.07)
        pin(x + 8.5, 35.07, x + 6, 35.07)
    s.append(Stroke([(64.9, 35.07), (77.83, 35.07)]))          # U1.3 to R1
    s.append(Stroke([(88.83, 35.07), (99.4, 35.07)]))          # R1 to R2
    ring = [(110.4, 35.07), (120, 35.07), (120, 70), (30, 70), (30, 35.03), (35.1, 35.03)]
    s.append(Stroke(ring))                                     # R2 round to U1.1, past everything
    s.append(Stroke([(64.9, 51.37), (70.2, 51.37), (70.2, 56.8)]))
    tips.append((70.2, 56.8))                                  # the ground's own mark, on its first bar
    s += [Stroke([(70.2 - w, y), (70.2 + w, y)]) for w, y in ((1.7, 56.8), (1.1, 57.6), (0.4, 58.4))]
    for x, y in tips:
        s += mark(x, y)
    s += _write("U1", 41, 28) + _write("DATA", 45, 70 - 24)
    for ref, value, x in (("R1", "2K7", 80.5), ("R2", "4K3", 102)):
        s += _write(ref, x, 28) + _write(value, x, 31.5)
    for n, x, y in (("1", 36, 34.4), ("2", 36, 50.8), ("3", 61.5, 34.4), ("4", 61.5, 50.8)):
        s += _write(n, x, y)
    s += _write("NET", 91, 34.4) + _write("TANK", 80, 90) + _write("PEN", 80, 95)
    return Page(1, 150, 100, s)


@pytest.mark.parametrize("mark", [lambda x, y: [_dot(x, y)], lambda x, y: _cross(x, y, False),
                                  lambda x, y: _cross(x, y, True)], ids=["dots", "crosses", "stars"])
def test_a_plotted_drawing_becomes_a_circuit(mark):
    page = _drawing(mark)
    lines = len(page.strokes)
    assert plotted.is_plotted(page)
    plotted.read_plotted(page, _reader(*WORDS))
    assert {t.text for t in page.texts} >= {"U1", "R1", "R2", "2K7", "4K3", "NET", "TANK", "DATA"}
    assert len(page.strokes) < lines - 40

    c = marked.recognise(page)
    parts = {p.ref: p for p in c.parts}
    assert set(parts) == {"U1", "R1", "R2"}
    assert (parts["R1"].value, parts["R2"].value) == ("2K7", "4K3")
    assert sorted(p.number for p in parts["U1"].pins) == ["1", "2", "3", "4"]

    nets = recognise.netlist([c], {id(p): p.ref for p in c.parts})
    ends = {pin: name for name, pins in nets.items() for pin in pins}
    assert ends["U1", "4"] == "GND"
    assert ends["U1", "3"] == ends["R1", _pin(parts["R1"], "left")] != ends["R1", _pin(parts["R1"], "right")]
    assert ends["R1", _pin(parts["R1"], "right")] == ends["R2", _pin(parts["R2"], "left")] == "NET"
    assert ends["U1", "1"] == ends["R2", _pin(parts["R2"], "right")]   # the ring is a wire, not a part's outline


def _pin(part, side: str) -> str:
    return (min if side == "left" else max)(part.pins, key=lambda p: p.at[0]).number


def test_words_that_run_up_the_page_turn_it_upright():
    page = Page(1, 100, 60, _write("DATA", 20, 50, 90) + _write("TANK", 30, 50, 90) + _write("NET", 40, 50, 90))
    plotted.read_plotted(page, _reader(*WORDS))
    assert (page.width, page.height) == (60, 100)
    assert {(t.text, t.angle) for t in page.texts} == {("DATA", 0), ("TANK", 0), ("NET", 0)}


def test_circles_coils_and_wire_corners_are_no_letters():
    round_ = _dot(10, 10, 0.9)
    edge = Stroke(round_.points)
    coil = [Stroke([(20 + k * 1.5 + 0.75 - 0.75 * math.cos(a * math.pi / 6), 10 - 0.9 * math.sin(a * math.pi / 6))
                    for a in range(7)]) for k in range(4)]
    assert plotted._signs([round_, edge, *coil]) == {0, 1, 2, 3, 4, 5}
    page = Page(1, 100, 100, _write("DATA", 20, 50) + _write("TANK", 20, 60) + [
        Stroke([(60, 48.2), (61.2, 48.2), (60.3, 50)]), Stroke([(60.3, 50), (60.3, 80)])])       # a 7 with a wire on it
    plotted.read_plotted(page, _reader(*WORDS, "7"))
    assert [t.text for t in page.texts] == ["DATA", "TANK"] or [t.text for t in page.texts] == ["TANK", "DATA"]
    assert len(page.strokes) == 2


@pytest.mark.parametrize("raw, text", [("F\x01DUC\x01AL", "FIDUCIAL"), ("C\x01\x01", "C11"), ("S\x01", "S1"),
                                       ("GDO0IATEST)", "GDO0(ATEST)")])
def test_the_bar_is_1_or_i_by_its_neighbours(raw, text):
    assert plotted._spell(raw) == text


def test_rows_a_hair_apart_are_one_and_all_others_stay_apart():
    level = marked.Levels([10.0, 10.1, 10.9, 11.3, 30.0], 2.0)
    assert level(10.0) == level(10.1) < level(10.9) < level(11.3) < level(30.0)
    assert all(v / 2 == round(v / 2) for v in map(level, (10.0, 10.9, 11.3, 30.0)))
    assert level(10.1) < level(10.5) < level(10.9) and level(31) - level(30) == 1 and level(9) == level(10) - 1


def test_a_triangle_on_a_mark_is_a_ground():
    hanging = Stroke([(8, 10), (12, 10), (10, 12), (8, 10)])
    assert list(marked._grounds([hanging], [(10.0, 10.0)], 1.0)) == [0]
    assert not marked._grounds([hanging], [(10.0, 14.0)], 1.0)


def test_a_page_with_its_text_is_not_read_again():
    page = Page(1, 100, 100, _write("DATA", 20, 50), [Text("DATA", 1, 1, 0, 2, 5)])
    assert not plotted.is_plotted(page)


def test_without_ocr_the_page_is_refused_with_the_reason(tmp_path, monkeypatch):
    pdf = tmp_path / "s.pdf"
    pdf.write_bytes(b"%PDF")
    monkeypatch.setattr(reader, "read", lambda src, pages: [_drawing(lambda x, y: [_dot(x, y)])])
    monkeypatch.setattr(importer.ocr, "available", lambda: False)
    with pytest.raises(ToolInputError, match="takes OCR to read") as e:
        importer.convert(None, pdf, output_dir=tmp_path / "out")
    assert "image extra" in e.value.remedy


def test_lines_filled_band_by_band_are_lines_again():
    def band(x0, y0, x1, y1):
        return Stroke([(x0, y0), (x1, y0), (x1, y1), (x0, y1), (x0, y0)], 0.02, (0.0,), filled=True)

    strokes = [band(0, 10 + 0.02 * k, 20, 10.02 + 0.02 * k) for k in range(10)]      # a line 0.2 wide
    strokes += [band(30, 5 + 0.02 * k, 33, 5.02 + 0.02 * k) for k in range(100)]     # a solid box, 3 x 2
    page = Page(1, 100, 100, strokes, [])
    assert plotted.is_filled(page)
    plotted._bands(page)
    line, box = sorted(page.strokes, key=lambda s: len(s.points))
    assert len(line.points) == 2 and abs(line.width - 0.2) < 0.01 and abs(line.points[0][1] - 10.1) < 0.01
    assert box.filled and tuple(round(v, 2) for v in box.box) == (30, 5, 33, 7)
