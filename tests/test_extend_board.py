"""extend_board: move the sides of the outline, zones along them follow, the rest stays."""

from __future__ import annotations

import pytest

from kicad_mcp import server
from pcb_fixture import build_board, mm, pcbnew, pt

pytestmark = pytest.mark.requires_kicad


def _zone_box(board, name):
    (z,) = [z for z in board.Zones() if z.GetZoneName() == name]
    b = z.GetBoundingBox()
    return tuple(round(pcbnew.ToMM(v), 3) for v in (b.GetLeft(), b.GetTop(), b.GetRight(), b.GetBottom()))


def _add_keepout(path):
    board = pcbnew.LoadBoard(str(path))
    z = pcbnew.ZONE(board)
    z.SetIsRuleArea(True)
    z.SetDoNotAllowFootprints(True)
    z.SetZoneName("KEEPOUT")
    ls = pcbnew.LSET()
    ls.AddLayer(pcbnew.F_Cu)
    z.SetLayerSet(ls)
    o = z.Outline()
    o.NewOutline()
    for x, y in [(5, 5), (15, 5), (15, 12), (5, 12)]:
        o.Append(mm(x), mm(y))
    board.Add(z)
    pcbnew.SaveBoard(str(path), board)


def test_bottom_grows_and_the_pour_follows(tmp_path):
    path = build_board(tmp_path / "b.kicad_pcb")
    _add_keepout(path)
    before = pcbnew.LoadBoard(str(path))
    fp_before = before.FindFootprintByReference("J1").GetPosition()

    out = server.extend_board(str(path), bottom=10)

    assert out["live"] is False
    assert out["outline_before"] == {"x": 0.0, "y": 0.0, "width": 40.0, "height": 30.0}
    assert out["outline_after"] == {"x": 0.0, "y": 0.0, "width": 40.0, "height": 40.0}
    assert out["edge_shapes_moved"] == 3  # the bottom side and the two sides ending on it
    assert [z["name"] for z in out["zones"]] == ["GND_POUR"]
    assert out["zones"][0]["moves"] == {"bottom": 10.0}

    after = pcbnew.LoadBoard(str(path))
    assert server.validate_board_outline(str(path))["valid"] is True
    assert _zone_box(after, "GND_POUR") == (1.0, 1.0, 39.0, 39.0)
    assert _zone_box(after, "KEEPOUT") == (5.0, 5.0, 15.0, 12.0)
    assert after.FindFootprintByReference("J1").GetPosition() == fp_before
    cutouts = [d for d in after.GetDrawings()
               if d.GetLayer() == pcbnew.Edge_Cuts and d.GetShape() == pcbnew.SHAPE_T_CIRCLE]
    assert cutouts[0].GetCenter() == pt(30, 15)


def test_a_rectangle_outline_and_all_sides(tmp_path):
    path = build_board(tmp_path / "b.kicad_pcb")
    server.set_board_outline(str(path), 0, 0, 40, 30)

    out = server.extend_board(str(path), left=2, right=3, top=1, bottom=-5)

    assert out["outline_after"] == {"x": -2.0, "y": -1.0, "width": 45.0, "height": 26.0}
    assert out["edge_shapes_moved"] == 1
    assert _zone_box(pcbnew.LoadBoard(str(path)), "GND_POUR") == (-1.0, 0.0, 42.0, 24.0)


def test_nothing_to_do_or_too_much(tmp_path):
    path = build_board(tmp_path / "b.kicad_pcb")
    assert server.extend_board(str(path))["error"]
    assert server.extend_board(str(path), bottom=-40)["error"]
    assert server.validate_board_outline(str(path))["outlines"][0]["bbox"]["height"] == 30.0
