"""Drawing on a real board: zones, keepouts, tracks, vias, text, graphics -- checked by reading the file back and by DRC."""

from __future__ import annotations

import json
import subprocess

import pytest

from kicad_mcp import copper
from kicad_mcp.errors import ToolInputError

from project_fixture import demo, _demo_template  # noqa: F401 - fixtures

pytestmark = pytest.mark.requires_kicad
pcbnew = pytest.importorskip("pcbnew")


def _board(demo):
    return demo / "demo.kicad_pcb"


def _load(demo):
    return pcbnew.LoadBoard(str(_board(demo)))


def test_ground_plane_on_the_board_outline(demo):
    out = copper.add_zone(_board(demo), "GND", ["B.Cu"], points="board", inset=0.5, name="GND_B")
    assert out["filled"] == 1 and out["filled_area_mm2"] > 400
    (zone,) = [z for z in _load(demo).Zones() if z.GetZoneName() == "GND_B"]
    assert zone.GetNetname() == "GND" and zone.IsFilled()


def test_zone_on_a_non_copper_layer_is_refused(demo):
    with pytest.raises(ToolInputError):
        copper.add_zone(_board(demo), "GND", ["F.SilkS"], rect={"x": 0, "y": 0, "width": 5, "height": 5})


def test_keepout_blocks_tracks_in_drc(demo):
    copper.add_rule_area(_board(demo), ["F.Cu", "B.Cu"], rect={"x": 10, "y": 2, "width": 8, "height": 16},
                         name="NO_COPPER")
    (area,) = [z for z in _load(demo).Zones() if z.GetIsRuleArea()]
    assert area.GetDoNotAllowTracks() and area.GetDoNotAllowVias()
    report = demo / "d.json"
    subprocess.run(["kicad-cli", "pcb", "drc", "--format", "json", "-o", str(report), str(_board(demo))],
                   capture_output=True, check=False, stdin=subprocess.DEVNULL)
    kinds = {v["type"] for v in json.loads(report.read_text())["violations"]}
    assert "items_not_allowed" in kinds  # the routed tracks cross it


def test_tracks_take_the_net_class_width_and_vias_its_size(demo):
    out = copper.add_tracks_vias(_board(demo), [{"net": "OUT", "layer": "B.Cu", "points": [[22, 12], [22, 17]]}],
                                 [{"net": "OUT", "x": 22, "y": 17}])
    assert out["tracks_added"] == 1 and out["vias_added"] == 1
    assert out["segments"][0]["net"] == "/OUT"
    pcb = _load(demo)
    nc = pcb.GetDesignSettings().m_NetSettings.GetDefaultNetclass()
    back = [t for t in pcb.GetTracks() if t.GetLayer() == pcbnew.B_Cu and not isinstance(t, pcbnew.PCB_VIA)]
    assert back and back[-1].GetWidth() == nc.GetTrackWidth()
    via = [t for t in pcb.GetTracks() if isinstance(t, pcbnew.PCB_VIA)][-1]
    assert via.GetWidth(pcbnew.F_Cu) == nc.GetViaDiameter()


def test_unknown_net_is_refused_with_close_names(demo):
    with pytest.raises(ToolInputError) as err:
        copper.add_tracks_vias(_board(demo), [{"net": "OU", "points": [[0, 0], [1, 1]]}])
    assert "/OUT" in err.value.remedy


def test_text_on_the_back_is_mirrored(demo):
    copper.add_text(_board(demo), "REV 1", 15, 18, layer="B.SilkS")
    (t,) = [d for d in _load(demo).GetDrawings() if isinstance(d, pcbnew.PCB_TEXT)]
    assert t.GetText() == "REV 1" and t.IsMirrored() and t.GetLayer() == pcbnew.B_SilkS


def test_graphics_of_every_kind(demo):
    out = copper.add_graphics(_board(demo), [
        {"type": "line", "start": [1, 1], "end": [5, 1]},
        {"type": "rect", "x": 1, "y": 2, "end": [3, 4], "layer": "User.Comments"},
        {"type": "circle", "center": [3, 17], "radius": 1, "filled": True},
        {"type": "arc", "center": [10, 17], "radius": 1, "start_angle": 0, "end_angle": 180},
        {"type": "polygon", "points": [[6, 16], [8, 16], [7, 18]], "filled": True},
    ])
    assert [a["type"] for a in out["added"]] == ["line", "rect", "circle", "arc", "polygon"]


def test_thermal_vias_fill_the_largest_pad(demo):
    pcb = _load(demo)
    grid = copper.thermal_via_grid(pcb, "J1", None, 0, 0, None, 0.4, 0.2, None)
    assert grid and all(v["net"] for v in grid)


def test_remove_zones_by_name(demo):
    copper.add_zone(_board(demo), "GND", ["B.Cu"], points="board", name="A")
    out = copper.remove_zones(_board(demo), name="A")
    assert out["removed"] == [{"name": "A", "net": "GND"}]
    assert not list(_load(demo).Zones())
