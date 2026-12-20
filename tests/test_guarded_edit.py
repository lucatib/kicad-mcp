"""The DRC gate in front of every copper proposal: what was wrong before is no bar, anything new is."""

from __future__ import annotations

import pytest

from kicad_mcp import copper, pcb_engineering as pe, pcb_file, server as s

pytestmark = pytest.mark.requires_kicad

HEAD = """(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (38 "B.Mask" user) (39 "F.Mask" user)
    (44 "Edge.Cuts" user))
  (net 0 "") (net 1 "A") (net 2 "B") (net 3 "GND")
  (gr_rect (start 0 0) (end 40 30) (stroke (width 0.05) (type default)) (fill no) (layer "Edge.Cuts"))
"""


def part(ref, x, y, net):
    return (f'(footprint "T:{ref}" (layer "F.Cu") (at {x} {y}) (property "Reference" "{ref}" (at 0 0)'
            f' (layer "F.SilkS") (hide yes) (effects (font (size 1 1) (thickness 0.15))))'
            f' (pad "1" thru_hole circle (at 0 0) (size 1.6 1.6) (drill 0.8) (layers "*.Cu" "*.Mask")'
            f' (net {net} "{["", "A", "B", "GND"][net]}")))\n')


def segment(x1, y1, x2, y2, net, width=0.25):
    return f'(segment (start {x1} {y1}) (end {x2} {y2}) (width {width}) (layer "F.Cu") (net {net}))\n'


#: A is joined by a track thinner than the board allows: one error, there before any edit. B is open.
BODY = (part("J1", 5, 5, 1) + part("J2", 35, 5, 1) + part("J3", 5, 10, 2) + part("J4", 35, 10, 2)
        + segment(5, 5, 35, 5, 1, width=0.05))
POURS = "".join(f"""(zone (net 3) (net_name "GND") (layer "{layer}") (hatch edge 0.5)
  (connect_pads (clearance 0.3)) (min_thickness 0.25) (fill yes (thermal_gap 0.3) (thermal_bridge_width 0.3))
  (polygon (pts (xy 1 14) (xy 39 14) (xy 39 29) (xy 1 29))))\n""" for layer in ("F.Cu", "B.Cu"))


@pytest.fixture
def board(tmp_path):
    path = tmp_path / "b.kicad_pcb"
    path.write_text(HEAD + BODY + POURS + part("J5", 5, 20, 3) + ")", encoding="utf-8")
    path.with_suffix(".kicad_pro").write_text("{}")
    copper.fill_zones(path)
    return path


def edit(board, operation):
    before = board.read_bytes()
    out = pe.edit(s.install(), str(board), True, lambda path: operation(path) or {})
    assert out["applied"] == (board.read_bytes() != before)
    return out


def test_an_older_error_elsewhere_does_not_stop_a_clean_edit(board):
    out = s.via_stitching(str(board), pitch_mm=5, apply=True)
    assert out["applied"], out
    assert out["errors"] == out["errors_before"] == 1


def test_a_new_error_is_refused_and_named(board):
    out = edit(board, lambda path: copper.add_tracks_vias(
        path, vias=[dict(net="B", x=20, y=5.4, diameter=.6, drill=.3)]))
    assert not out["applied"] and "1 clearance" in out["reason"], out


def test_a_new_error_is_not_paid_for_by_an_old_one(board):
    """As many errors as before, of the same type, but not the same ones."""
    def swap(path):
        text = path.read_text(encoding="utf-8")
        assert text.count("(width 0.05)") >= 1
        path.write_text(text.replace("(width 0.05)\n\t\t(layer \"F.Cu\")", "(width 0.25)\n\t\t(layer \"F.Cu\")"),
                        encoding="utf-8")
        copper.add_tracks_vias(path, tracks=[dict(net="B", layer="F.Cu", points=[[5, 10], [35, 10]], width=.05)])
    out = edit(board, swap)
    assert not out["applied"] and "track_width" in out["reason"], out
    assert out["errors"] == out["errors_before"] == 1


def test_an_opened_net_is_not_paid_for_by_a_closed_one(board):
    def swap(path):
        api, pcb, _ = copper._open(path)
        for track in list(pcb.GetTracks()):
            pcb.Delete(track)
        copper._save(api, pcb, path)
        copper.add_tracks_vias(path, tracks=[dict(net="B", layer="F.Cu", points=[[5, 10], [35, 10]], width=.25)])
    out = edit(board, swap)
    assert out["unconnected"] == 1
    assert not out["applied"] and "open" in out["reason"] and "A" in out["reason"], out


def test_silkscreen_warnings_are_reported_but_do_not_refuse(board):
    def text(path):
        source = path.read_text(encoding="utf-8").rstrip()
        path.write_text(source[:-1] + '(gr_text "OVER THE EDGE" (at 40 28 0) (layer "F.SilkS")'
                        ' (effects (font (size 1 1) (thickness 0.15)))))', encoding="utf-8")
    out = edit(board, text)
    assert out["applied"] and out["new_warnings"], out


def test_a_dangling_track_still_refuses(board):
    out = edit(board, lambda path: copper.add_tracks_vias(
        path, tracks=[dict(net="B", layer="F.Cu", points=[[5, 10], [12, 12]], width=.25)]))
    assert not out["applied"] and "track_dangling" in out["reason"], out
