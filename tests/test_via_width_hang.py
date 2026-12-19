"""Boards that already have vias must not stall the geometry tools.

KiCad 10 asserts when PCB_VIA.GetWidth() gets no layer, and the failed assert
stalls the call: many seconds at best, minutes on a demo board. Each check runs
in a child process, because a stuck pcbnew call cannot be interrupted in-process.
"""
import subprocess
import sys
import textwrap

import pytest

from test_fixture import make_board

pytestmark = pytest.mark.requires_kicad

ZONE = """(zone (net 1)(net_name "A")(layer "{0}")(hatch edge 0.5)(connect_pads (clearance 0.2))
    (min_thickness 0.2)(fill yes (thermal_gap 0.3)(thermal_bridge_width 0.3))
    (polygon (pts (xy 5 25)(xy 45 25)(xy 45 38)(xy 5 38)))
    (filled_polygon (layer "{0}")(pts (xy 5 25)(xy 45 25)(xy 45 38)(xy 5 38))))"""


def with_via(tmp_path, extra=""):
    board = make_board(tmp_path)
    text = board.read_text().rstrip()[:-1]
    board.write_text(text + '(via (at 25 30)(size 0.6)(drill 0.3)(layers "F.Cu" "B.Cu")(net 1))' + extra + ")")
    return board


def child(code, board):
    run = subprocess.run([sys.executable, "-c", textwrap.dedent(code), str(board)],
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)
    assert run.returncode == 0, run.stderr[-2000:]
    assert "GetWidth called without a layer" not in run.stdout + run.stderr
    return run.stdout


def test_test_points_on_a_board_with_vias(tmp_path):
    out = child("""
        import sys
        from kicad_mcp import server as s
        print("covered", s.place_bottom_test_points(sys.argv[1])["covered"])
        """, with_via(tmp_path))
    assert "covered 2" in out


def test_via_stitching_keeps_off_the_vias_there(tmp_path):
    out = child("""
        import sys
        from math import dist
        from pathlib import Path
        from kicad_mcp import pcb_engineering as pe
        sites = pe.holes(Path(sys.argv[1]), "A", 2, 0.6, 0.3)["sites"]
        print("sites", len(sites) > 10, min(dist((h["x"], h["y"]), (25, 30)) for h in sites) >= 0.8)
        """, with_via(tmp_path, ZONE.format("F.Cu") + ZONE.format("B.Cu")))
    assert "sites True True" in out
