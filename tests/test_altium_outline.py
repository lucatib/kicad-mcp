"""What Altium draws round a board must not become part of its cut."""

import re

import pytest

from kicad_mcp.altium import outline

SQUARE = [(0.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)]


def line(a, b, layer="Edge.Cuts"):
    return (f'\t(gr_line\n\t\t(start {a[0]} {a[1]})\n\t\t(end {b[0]} {b[1]})\n\t\t(stroke\n\t\t\t(width 0.1)\n'
            f'\t\t\t(type solid)\n\t\t)\n\t\t(layer "{layer}")\n\t)\n')


def circle(c, r):
    return f'\t(gr_circle\n\t\t(center {c[0]} {c[1]})\n\t\t(end {c[0] + r} {c[1]})\n\t\t(layer "Edge.Cuts")\n\t)\n'


def ring(points):
    return "".join(line(a, b) for a, b in zip(points, points[1:] + points[:1]))


def layers(text):
    return re.findall(r'\(layer "([^"]+)"\)', text)


def test_a_larger_module_drawn_round_the_board_leaves_the_cut():
    module = [(0.02, 0.02), (120.0, 0.02), (120.0, 39.98), (0.02, 39.98)]   # hw0106 is 0.02 mm off too
    text, moved = outline.clean(ring(SQUARE) + ring(module) + circle((110.0, 20.0), 2.0), SQUARE)
    assert layers(text) == ["Edge.Cuts"] * 4 + ["Dwgs.User"] * 5 and moved == 5


def test_cutouts_and_milling_that_overruns_the_edge_stay():
    slot = [(49.0, 10.0), (51.5, 10.0), (51.5, 12.0), (49.0, 12.0)]
    drawn = ring(SQUARE) + circle((20.0, 20.0), 3.0) + ring(slot)
    assert outline.clean(drawn, SQUARE) == (drawn, 0)


def test_other_layers_are_left_alone():
    drawn = ring(SQUARE) + line((200.0, 0.0), (300.0, 0.0), "F.SilkS")
    assert outline.clean(drawn, SQUARE) == (drawn, 0)


def test_without_an_outline_nothing_moves():
    drawn = ring(SQUARE)
    assert outline.clean(drawn, []) == (drawn, 0)


def test_board_vertices_with_an_arc_become_points():
    # A 20 mm disc: Altium keeps the arc's centre, radius and angles with its first vertex.
    row = {"VX0": "0mm", "VY0": "10mm", "KIND0": "1", "CX0": "10mm", "CY0": "10mm", "R0": "10mm",
           "SA0": "180", "EA0": "360", "VX1": "20mm", "VY1": "10mm", "KIND1": "1", "CX1": "10mm", "CY1": "10mm",
           "R1": "10mm", "SA1": "0", "EA1": "180"}
    points = outline.vertices(row, (100.0, 50.0))
    xs, ys = zip(*points)
    assert (min(xs), max(xs)) == pytest.approx((100, 120), abs=0.01) and (min(ys), max(ys)) == pytest.approx((30, 50), abs=0.01)


def test_parts_parked_off_the_board_are_named():
    parts = [("R1", 10.0, 10.0), ("J1", 51.0, 20.0), ("R11", 70.0, 20.0), ("", 90.0, 90.0)]
    assert outline.off_board(parts, SQUARE) == ["R11"]


def test_a_milling_path_outside_the_board_leaves_the_cut():
    # CS3098A: the panel's milling follows the edge from outside, touching it, and cuts nothing of the board.
    path = [(10.0, 0.0), (30.0, 0.0), (30.0, -2.0), (10.0, -2.0)]
    text, moved = outline.clean(ring(SQUARE) + ring(path), SQUARE)
    assert moved == 4 and layers(text)[:4] == ["Edge.Cuts"] * 4


def test_a_side_drawn_twice_is_cut_once():
    # CS1445E: a rectangle outside the board shares a stretch of its edge.
    strip = [(10.0, 0.0), (30.0, 0.0), (30.0, -5.0), (10.0, -5.0)]
    text, moved = outline.clean(ring(SQUARE) + ring(strip) + line((0.0, 40.0), (0.0, 0.0)), SQUARE)
    assert layers(text) == ["Edge.Cuts"] * 4 + ["Dwgs.User"] * 5 and moved == 5


def test_a_fillet_drawn_twice_is_cut_once():
    # hw0113: the same rounded corner on two layers, 0.02 mm apart.
    def arc(d):
        return (f'\t(gr_arc\n\t\t(start {0 + d} 5)\n\t\t(mid 1.4645 {1.4645 + d})\n\t\t(end 5 {0 + d})\n'
                '\t\t(layer "Edge.Cuts")\n\t)\n')
    corner = [(0.0, 5.0), (1.4645, 1.4645), (5.0, 0.0), (50.0, 0.0), (50.0, 40.0), (0.0, 40.0)]
    sides = "".join(line(a, b) for a, b in zip(corner[2:], corner[3:] + corner[:1]))
    text, moved = outline.clean(sides + arc(0.0) + arc(0.02), corner)
    assert moved == 1 and layers(text) == ["Edge.Cuts"] * 5 + ["Dwgs.User"]
