from pathlib import Path
import pytest
from kicad_mcp import server as s
from kicad_mcp.board_edit import FootprintIndex

pytestmark = pytest.mark.requires_kicad


def make_board(tmp_path, second="B.Cu"):
    library = FootprintIndex(s.install(), tmp_path).entries["TestPoint"].path.as_posix()
    (tmp_path / "fp-lib-table").write_text(
        f'(fp_lib_table (version 7)(lib (name "TestPoint")(type "KiCad")(uri "{library}")(options "")(descr "")))')
    (tmp_path / "fixture.kicad_pro").write_text("{}")
    src = Path(__file__).parent / "fixtures/drc_parity/proj.kicad_pcb"
    board = tmp_path / "fixture.kicad_pcb"
    text = src.read_text().rstrip()[:-1] + """
    (net 1 "A")(net 2 "B")
    (gr_rect (start 0 0)(end 50 40)(stroke(width 0.05)(type default))(fill no)(layer "Edge.Cuts"))
    """
    for i, layer in enumerate(["B.Cu", second], 1):
        y = 10 + i*5
        text += f'(segment(start 10 {y})(end 40 {y})(width 0.3)(layer "{layer}")(net {i}))'
        for x in (10, 40):
            text += f"""(footprint "Test" (layer "F.Cu")(at {x} {y})
                (property "Reference" "J{x}{i}" (at 0 0)(layer "F.SilkS"))
                (pad "1" thru_hole circle (at 0 0)(size 2 2)(drill 1)(layers "*.Cu" "*.Mask")(net {i} "{'AB'[i-1]}")))"""
    board.write_text(text+")")
    return board


def test_bottom(tmp_path):
    p = make_board(tmp_path)
    r = s.place_bottom_test_points(str(p), apply=True)
    assert r.get("applied"), r
    assert r["covered"] == 2 and r["complete"]
    again = s.place_bottom_test_points(str(p))
    assert again["added"] == 0 and again["covered"] == 2


def test_front(tmp_path):
    p = make_board(tmp_path, "F.Cu")
    old = p.read_bytes()
    r = s.place_bottom_test_points(str(p), apply=True)
    assert not r["applied"] and r["uncovered"][0]["net"] == "B"
    assert r["top_suggestions"][0]["net"] == "B"
    assert p.read_bytes() == old
    r = s.place_bottom_test_points(str(p), allow_vias=True, allow_top=True, apply=True)
    assert r.get("applied") and r["vias"] == 1, r
    assert not r["top_flying"]


def test_pitch_blocks_partial_write(tmp_path):
    p = make_board(tmp_path)
    old = p.read_bytes()
    result = s.place_bottom_test_points(str(p), pitch_mm=40, flying_probe=False, apply=True)
    assert result["coverage_percent"] == 50 and not result["publishable"]
    assert p.read_bytes() == old


def test_flying_before_top(tmp_path):
    p = make_board(tmp_path)
    result = s.place_bottom_test_points(str(p), pitch_mm=40, allow_top=True, apply=True)
    assert result["applied"] and result["bed_of_nails"] == result["bottom_flying"] == 1
    assert result["top_flying"] == 0
    assert all(site["side"] == "bottom" for site in result["sites"])


def test_top_opt_in(tmp_path):
    p = make_board(tmp_path, "F.Cu")
    old = p.read_bytes()
    result = s.place_bottom_test_points(str(p), allow_top=True)
    assert result["top_flying"] == 1 and not result["applied"]
    assert p.read_bytes() == old
    result = s.place_bottom_test_points(str(p), allow_top=True, apply=True)
    assert result.get("applied") and result["complete"], result
    assert result["sites"][-1]["side"] == "top"
    again = s.place_bottom_test_points(str(p), allow_top=True)
    assert again["added"] == 0 and again["top_flying"] == 1

def test_probe_courtyards(tmp_path):
    p = make_board(tmp_path)
    p.write_text(p.read_text().replace(" 20)", " 16.4)").replace("(size 2 2)(drill 1)", "(size 1 1)(drill 0.5)"))
    result = s.place_bottom_test_points(str(p), pitch_mm=1.27)
    a, b = result["sites"]
    assert abs(a["x"] - b["x"]) >= 1.4
    assert not result["errors"]


def test_probe_via_respects_project_minima(tmp_path):
    import json
    from kicad_mcp import pcb_file

    path = make_board(tmp_path, "F.Cu")
    rules = dict(min_via_diameter=.92, min_through_hole_diameter=.46, min_track_width=.28)
    path.with_suffix(".kicad_pro").write_text(json.dumps({"board": {"design_settings": {"rules": rules}}}))
    result = s.place_bottom_test_points(str(path), allow_vias=True, apply=True)
    assert result["applied"] and result["vias"] == 1 and not result["errors"], result
    pcb = pcb_file.load(path)
    api = pcb_file._pcbnew()
    via, = [t for t in pcb.GetTracks() if isinstance(t, api.PCB_VIA)]
    assert via.GetWidth(api.F_Cu) >= 920000 and via.GetDrillValue() >= 460000
    assert all(t.GetWidth() >= 280000 for t in pcb.GetTracks() if not isinstance(t, api.PCB_VIA))
