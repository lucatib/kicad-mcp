"""PDF schematics whose words are pictures: which way a word stands, what is one word, and what is not."""

from __future__ import annotations

import numpy as np
import pytest

pytest.importorskip("cv2")

from kicad_mcp.pdf import pictured, plotted  # noqa: E402
from kicad_mcp.pdf.pictured import Piece  # noqa: E402
from kicad_mcp.pdf.reader import Page, Stroke  # noqa: E402

FONT = 1.8          # how tall a picture of a line of text is, in mm


def _piece(x: float, y: float, w: float, h: float) -> Piece:
    ink = np.zeros((round(h * 20), round(w * 20)), bool)
    ink[round(h * 4):round(h * 16), 2:-2] = True
    return Piece(0, x, x + w, y, y + h, ink)


def _words() -> list[Piece]:
    """Level words of several lengths, which tell how tall the font is."""
    return [_piece(10, 10 + 5 * k, w, FONT) for k, w in enumerate((5.0, 6.1, 7.3, 8.8, 9.9))]


def test_a_picture_as_wide_as_the_font_is_tall_runs_up_the_page():
    up = [_piece(60 + 4 * k, 20, FONT, h) for k, h in enumerate((5.2, 6.4, 8.1))]
    assert pictured._lying(_words() + up) == [False] * 5 + [True] * 3


def test_a_column_of_pin_numbers_is_no_word_on_its_side():
    column = [_piece(60, 20 + FONT * k, FONT - 0.05, FONT) for k in range(8)]
    assert not any(pictured._lying(_words() + column))


def test_numbers_side_by_side_are_not_one_and_a_split_word_is():
    apart = [_piece(20, 20, 1.1, FONT), _piece(21.16, 20, 1.1, FONT)]
    split = [_piece(40, 20, 3.0, FONT), _piece(43, 20, 1.4, FONT)]
    assert sorted(len(line) for line in pictured._lines(apart + split)) == [1, 1, 2]


def test_words_are_read_once_and_placed_on_the_page(monkeypatch):
    many = [p for k in range(4) for p in _words() for p in [Piece(0, p.u0 + 30 * k, p.u1 + 30 * k, p.v0, p.v1, p.ink)]]
    monkeypatch.setattr(pictured, "pieces", lambda path, number: many)
    asked = []

    def read(images):
        asked.extend(images)
        return [("OR NP", 0.9)] * len(images)

    white = Stroke([(9, 9), (30, 9), (30, 30), (9, 30), (9, 9)], color=(1.0, 1.0, 1.0), filled=True)
    page = Page(1, 200, 100, [white, Stroke([(0, 50), (90, 50)])])
    assert pictured.read_pictured(page, "x.pdf", read) == 20
    assert len(asked) == 5                                     # the same picture is not read twice
    assert {t.text for t in page.texts} == {"0R NP"}           # a zero ohm resistor, not the word "or"
    assert len(page.strokes) == 1                              # the white box behind the words is gone
    first = min(page.texts, key=lambda t: (t.x, t.y))
    assert (first.x, first.y) == pytest.approx((10.1, 10 + 0.8 * FONT), abs=0.1)


def test_a_page_with_few_pictures_is_left_alone(monkeypatch):
    monkeypatch.setattr(pictured, "pieces", lambda path, number: _words())
    assert pictured.read_pictured(Page(1, 100, 100, []), "x.pdf", None) == 0


def test_thick_lines_make_the_outline_they_draw():
    thin = [Stroke([(0, y), (90, y)], 0.1) for y in range(50, 60)]
    sides = [[(10, 10), (20, 10)], [(20, 20), (20, 10)], [(20, 20), (10, 20)], [(10, 10), (10, 20)]]
    page = Page(1, 100, 100, thin + [Stroke(s, 0.3) for s in sides])
    plotted.outlines(page)
    assert len(page.strokes) == 11
    assert page.strokes[-1].closed and page.strokes[-1].box == (10, 10, 20, 20)
