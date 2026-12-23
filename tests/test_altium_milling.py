"""What Altium mills away must be cut out of the KiCad board."""

import re

import pytest
from shapely.geometry import LineString, Polygon
from shapely.ops import unary_union

from kicad_mcp.altium import milling

SQUARE = [(0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)]
LAYERS = '\t(layers\n\t\t(25 "Edge.Cuts" user "Board")\n\t\t(55 "User.9" user "Milling")\n\t\t(47 "User.5" user "V-CUT")\n\t)\n'


def line(a, b, layer="Edge.Cuts", width=0.05):
    return (f'\t(gr_line\n\t\t(start {a[0]} {a[1]})\n\t\t(end {b[0]} {b[1]})\n\t\t(stroke\n\t\t\t(width {width})\n'
            f'\t\t\t(type solid)\n\t\t)\n\t\t(layer "{layer}")\n\t)\n')


def ring(points):
    return "".join(line(a, b) for a, b in zip(points, points[1:] + points[:1]))


def slot(x0, y0, x1, y1):
    """A slot along x or y, 1 mm wide, as KiCad imports a board cutout: two sides and two round ends."""
    if y0 == y1:
        ends = [((x0, y0 + .5), (x0 - .5, y0), (x0, y0 - .5)), ((x1, y1 - .5), (x1 + .5, y1), (x1, y1 + .5))]
    else:
        ends = [((x0 - .5, y0), (x0, y0 - .5), (x0 + .5, y0)), ((x1 + .5, y1), (x1, y1 + .5), (x1 - .5, y1))]
    arcs = "".join(f'\t(gr_arc\n\t\t(start {a[0]} {a[1]})\n\t\t(mid {m[0]} {m[1]})\n\t\t(end {b[0]} {b[1]})\n'
                   '\t\t(layer "Edge.Cuts")\n\t)\n' for a, m, b in ends)
    return arcs + line(ends[0][2], ends[1][0]) + line(ends[1][2], ends[0][0])


def board(*drawn):
    return "(kicad_pcb\n" + LAYERS + "".join(drawn) + ")\n"


def polys(text):
    return [Polygon([(float(x), float(y)) for x, y in re.findall(r"\(xy ([-\d.]+) ([-\d.]+)\)", block)])
            for block in re.findall(r"^\t\(gr_poly\n.*?^\t\)", text, re.M | re.S) if '"Edge.Cuts"' in block]


def on_edge(text, kind="line|arc"):
    return sum('"Edge.Cuts"' in b for _, b in re.findall(rf"^\t\(gr_({kind})\n(.*?)^\t\)", text, re.M | re.S))


def test_a_clean_board_is_left_as_it_is():
    text = board(ring(SQUARE), slot(10, 10, 10, 15), line((10, 10), (10, 15), "User.9", 1))
    assert milling.cut(text, SQUARE) == (text, 0)


def test_a_path_drawn_only_on_the_milling_layer_is_cut():
    # hw0124: slots under the relays exist only as 2 mm strokes on Altium's "Milling" layer.
    text, count = milling.cut(board(ring(SQUARE), line((10, 10), (30, 10), "User.9", 2)), SQUARE)
    [hole] = polys(text)
    assert count == 1 and on_edge(text) == 4
    assert hole.symmetric_difference(LineString([(10, 10), (30, 10)]).buffer(1)).area < 0.05


def test_overlapping_slots_become_one_hole():
    # hw0107: an L made of two slots, whose contours cross and make KiCad reject the outline.
    text, count = milling.cut(board(ring(SQUARE), slot(10, 10, 20, 10), slot(10, 10, 10, 20)), SQUARE)
    [hole] = polys(text)
    ell = unary_union([LineString([(10, 10), (20, 10)]).buffer(.5), LineString([(10, 10), (10, 20)]).buffer(.5)])
    assert count == 1 and on_edge(text) == 4 and hole.symmetric_difference(ell).area < 0.05


def test_a_line_that_closes_nothing_leaves_the_cut():
    # hwK35800a: a second outline cuts a corner the board does not cut.
    text, _ = milling.cut(board(ring(SQUARE), line((50.0, 39.95), (49.95, 40.0))), SQUARE)
    assert on_edge(text) == 4 and polys(text) == []


def test_an_outline_that_does_not_close_is_drawn_again():
    # hw0123: two sides that should meet stop short of the corner.
    text, _ = milling.cut(board(ring(SQUARE[:3] + [(0.0, 40.0)]).replace("(end 0.0 0.0)", "(end 0.0 1.0)")), SQUARE)
    [edge] = polys(text)
    assert on_edge(text) == 0 and edge.area == pytest.approx(2000, abs=0.01)


def test_a_slot_open_at_the_edge_notches_the_outline():
    text, _ = milling.cut(board(ring(SQUARE), line((45, 20), (52, 20), "User.9", 2)), SQUARE)
    [edge] = polys(text)
    assert on_edge(text) == 0 and edge.area == pytest.approx(2000 - 5 * 2 - 3.1416 / 2, abs=0.05)


def test_the_panel_path_along_the_edge_cuts_nothing():
    # CS3098A: the cutter that frees the board runs along its edge.
    text = board(ring(SQUARE), line((0, -1), (50, -1), "User.9", 2), line((0, 40), (50, 40), "User.9", 2))
    assert milling.cut(text, SQUARE) == (text, 0)


def test_scoring_is_not_milling():
    text = board(ring(SQUARE), line((0, 20), (50, 20), "User.5", 0.76))
    assert milling.cut(text, SQUARE) == (text, 0)


def test_what_a_closed_path_frees_falls_out_unless_it_carries_a_part():
    window = [(10, 10), (30, 10), (30, 30), (10, 30)]
    text = board(ring(SQUARE), *(line(a, b, "User.9", 2) for a, b in zip(window, window[1:] + window[:1])))
    assert [round(p.area) for p in polys(milling.cut(text, SQUARE)[0])] == [483]
    assert len(polys(milling.cut(text, SQUARE, [(20, 20)])[0])) == 2


def test_segments_of_a_few_nanometres_leave_the_cut():
    text, _ = milling.cut(board(ring(SQUARE), slot(10, 10, 10, 15), line((9.5, 10), (9.500002, 10.000002))), SQUARE)
    assert on_edge(text) == 8 and polys(text) == []


def test_a_step_of_a_few_micrometres_is_drawn_again():
    # CS3101B: 7 um between a slot's round end and its side, which KiCad reads as a crossing.
    stepped = slot(10, 10, 10, 15).replace("(start 9.5 15)", "(start 9.5 14.993)")
    text, _ = milling.cut(board(ring(SQUARE), stepped, line((9.5, 14.993), (9.5, 15))), SQUARE)
    assert on_edge(text) == 4 and len(polys(text)) == 1


def test_sides_that_overlap_are_drawn_again():
    # hw0124: two pieces of one side run 0.28 mm over each other.
    sides = line((0, 0), (0, 20.3)) + line((0, 20), (0, 40)) + ring(SQUARE).rsplit("\t(gr_line", 1)[0]
    text, _ = milling.cut(board(sides), SQUARE)
    assert on_edge(text) == 0 and len(polys(text)) == 1
