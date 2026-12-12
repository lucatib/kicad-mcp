"""route_board(allow_partial=True): lay an incomplete route instead of only reporting it.

By default a route that leaves a connection open changes nothing. On a dense
board that throws away everything the router did finish, so the caller can ask
for it. Locked copper stays either way, and a plan with no copper in it is never
applied: it could only take tracks away.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_mcp import board_edit, pcb_live, server

GRID = dict(grid=0.5, allow_vias=False)


def _pcbnew():
    return pytest.importorskip("pcbnew")


def _track(pcb, net, x1, x2, y):
    pcbnew = _pcbnew()
    t = pcbnew.PCB_TRACK(pcb)
    t.SetStart(pcbnew.VECTOR2I(pcbnew.FromMM(x1), pcbnew.FromMM(y)))
    t.SetEnd(pcbnew.VECTOR2I(pcbnew.FromMM(x2), pcbnew.FromMM(y)))
    t.SetWidth(pcbnew.FromMM(0.5))
    t.SetLayer(pcbnew.F_Cu)
    t.SetNet(pcb.FindNet(net))
    pcb.Add(t)
    return t


@pytest.fixture
def board(tmp_path: Path):
    """Two nets of two pads: OPEN can be routed, SHUT is not allowed any track."""
    pcbnew = _pcbnew()
    mm = pcbnew.FromMM
    pcb = pcbnew.BOARD()
    corners = ((0, 0), (40, 0), (40, 20), (0, 20))
    for (x1, y1), (x2, y2) in zip(corners, corners[1:] + corners[:1]):
        s = pcbnew.PCB_SHAPE(pcb)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetStart(pcbnew.VECTOR2I(mm(x1), mm(y1)))
        s.SetEnd(pcbnew.VECTOR2I(mm(x2), mm(y2)))
        pcb.Add(s)
    for name, y in (("OPEN", 5), ("SHUT", 15)):
        net = pcbnew.NETINFO_ITEM(pcb, name)
        pcb.Add(net)
        for end, x in (("A", 5), ("B", 35)):
            fp = pcbnew.FOOTPRINT(pcb)
            fp.SetReference(f"{name}_{end}")
            pcb.Add(fp)
            pad = pcbnew.PAD(fp)
            pad.SetNumber("1")
            pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
            pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetSize(pcbnew.VECTOR2I(mm(2), mm(2)))
            pad.SetDrillSize(pcbnew.VECTOR2I(mm(1), mm(1)))
            pad.SetLayerSet(pcbnew.PAD.PTHMask())
            fp.Add(pad)
            fp.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
            pad.SetNet(net)
    path = tmp_path / "p.kicad_pcb"
    path.with_suffix(".kicad_pro").write_text("{}")
    path.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "shut" (constraint disallow track) (condition "A.NetName == \'SHUT\'"))\n',
        encoding="utf-8")
    pcbnew.SaveBoard(str(path), pcb)
    return path


def _nets_with_tracks(path):
    return {str(t.GetNetname()) for t in _pcbnew().LoadBoard(str(path)).GetTracks()}


@pytest.mark.requires_kicad
def test_by_default_an_incomplete_route_changes_nothing(board):
    before = board.read_bytes()
    out = board_edit.route(board, **GRID)
    assert out["nets_routed"] == 1 and out["nets_failed"] == 1
    assert not out["applied"] and "partial" not in out
    assert board.read_bytes() == before


@pytest.mark.requires_kicad
def test_allow_partial_lays_the_nets_that_were_routed(board):
    out = board_edit.route(board, allow_partial=True, **GRID)
    assert out["applied"] and out["partial"]
    assert [f["net"] for f in out["failed"]] == ["SHUT"]
    assert _nets_with_tracks(board) == {"OPEN"}


@pytest.mark.requires_kicad
def test_allow_partial_keeps_locked_copper_of_a_failed_net(board):
    pcbnew = _pcbnew()
    pcb = pcbnew.LoadBoard(str(board))
    track = _track(pcb, "SHUT", 5, 15, 15)
    track.SetLocked(True)
    uid = track.m_Uuid.AsString()
    pcbnew.SaveBoard(str(board), pcb)

    assert board_edit.route(board, allow_partial=True, **GRID)["applied"]
    assert uid in {t.m_Uuid.AsString() for t in pcbnew.LoadBoard(str(board)).GetTracks()}


@pytest.mark.requires_kicad
def test_allow_partial_never_only_takes_tracks_away(board):
    pcbnew = _pcbnew()
    pcb = pcbnew.LoadBoard(str(board))
    _track(pcb, "SHUT", 5, 15, 15)
    pcbnew.SaveBoard(str(board), pcb)
    before = board.read_bytes()

    out = board_edit.route(board, nets=["SHUT"], allow_partial=True, **GRID)
    assert out["taken_up"] == 1 and out["tracks"] == 0
    assert not out["applied"] and "partial" not in out
    assert board.read_bytes() == before


@pytest.mark.requires_kicad
def test_allow_partial_dry_run_writes_nothing(board):
    before = board.read_bytes()
    out = board_edit.route(board, allow_partial=True, dry_run=True, **GRID)
    assert not out["applied"] and "partial" not in out
    assert board.read_bytes() == before


@pytest.mark.requires_kicad
def test_a_complete_route_is_not_called_partial(board):
    out = board_edit.route(board, nets=["OPEN"], allow_partial=True, **GRID)
    assert out["applied"] and "partial" not in out


def _session(lay):
    """Stands in for a Freerouting run that left a connection open."""
    def run(pcbnew, pcb, *args):
        for t in list(pcb.GetTracks()):
            pcb.Delete(t)
        if lay:
            _track(pcb, "OPEN", 5, 35, 5)
        return {"unconnected": 1, "unrouted": 1, "violations": 0}, []
    return run


@pytest.mark.requires_kicad
@pytest.mark.parametrize("lay, allow_partial, applied", [
    (True, True, True), (True, False, False), (False, True, False)])
def test_freerouting_partial_on_a_file(board, monkeypatch, lay, allow_partial, applied):
    monkeypatch.setattr(board_edit, "_freeroute", _session(lay))
    before = board.read_bytes()
    out = board_edit.freeroute(board, allow_partial=allow_partial)
    assert out["applied"] is applied and out.get("partial", False) is applied
    assert (board.read_bytes() != before) is applied


def _live(board):
    return SimpleNamespace(save_as=lambda path, **kw: Path(path).write_bytes(board.read_bytes()),
                           get_tracks=list, get_vias=list)


@pytest.mark.requires_kicad
@pytest.mark.parametrize("allow_partial", [True, False])
def test_live_grid_partial(board, monkeypatch, allow_partial):
    laid = []
    monkeypatch.setattr(pcb_live, "apply_route", lambda live, removed, tracks, vias, **kw: laid.extend(tracks))
    out = board_edit.route_live(_live(board), board, nets=None, exclude=None, first=None, via_cost=10.0,
                                layer_cost=None, passes=None, edge_clearance=None, keep_existing=False,
                                allow_partial=allow_partial, **GRID)
    assert out["applied"] is allow_partial and out.get("partial", False) is allow_partial
    assert {t[0] for t in laid} == ({"OPEN"} if allow_partial else set())


@pytest.mark.requires_kicad
@pytest.mark.parametrize("allow_partial", [True, False])
def test_live_freerouting_partial(board, monkeypatch, allow_partial):
    laid = []
    monkeypatch.setattr(board_edit, "_freeroute", _session(True))
    monkeypatch.setattr(pcb_live, "apply_route", lambda live, removed, tracks, vias, **kw: laid.extend(tracks))
    out = board_edit.freeroute_live(_live(board), board, allow_partial=allow_partial)
    assert out["applied"] is allow_partial and out.get("partial", False) is allow_partial
    assert len(laid) == int(allow_partial)


@pytest.mark.parametrize("live", [None, object()])
@pytest.mark.parametrize("router, name", [("grid", "route"), ("freerouting", "freeroute")])
@pytest.mark.parametrize("asked", [{}, {"allow_partial": True}])
def test_route_board_passes_allow_partial_on(tmp_path, monkeypatch, live, router, name, asked):
    seen = {}

    def route(*args, **kwargs):
        seen.update(kwargs)
        return {"applied": False}

    monkeypatch.setattr(server, "_live_for", lambda board: live)
    monkeypatch.setattr(board_edit, name if live is None else f"{name}_live", route)
    server.route_board(str(tmp_path / "x.kicad_pcb"), router=router, **asked)
    assert seen["allow_partial"] is bool(asked)
