"""The router with a board's own rules, kept copper, and tracks that follow a moved footprint."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_mcp import autoroute, drc_rules

S = autoroute.Shape
DRU = """(version 1)
# a comment, with a ' quote
(rule "HV to ground"
  (constraint clearance (min 5mm))
  (condition "A.NetName == 'HV*' && B.NetName == 'GND'"))
(rule "Ground on the back"
  (layer "F.Cu")
  (constraint disallow track)
  (condition "A.NetName == 'GND'"))
(rule "No vias" (constraint disallow via) (condition "A.Type == 'Via'"))
(rule "Socket" (constraint clearance (min 1.2mm))
  (condition "A.Type == 'Pad' && B.Type == 'Pad' && A.memberOfFootprint('V?') && B.memberOfFootprint('V?')"))
(rule "Odd" (constraint clearance (min 9mm)) (condition "A.intersectsCourtyard('X')"))
"""


class TestRules:
    rules = drc_rules.parse(DRU)

    def test_pairwise_clearance_either_way_round(self):
        hv = drc_rules.Item("Track", "HV1", "HV", "F.Cu")
        gnd = drc_rules.Item("Pad", "GND", "GND", None, "J1", "Through-hole")
        assert self.rules.value("clearance", hv, gnd) == 5.0
        assert self.rules.value("clearance", gnd, hv) == 5.0
        assert self.rules.value("clearance", hv, drc_rules.Item("Pad", "SIG")) is None

    def test_later_rule_wins(self):
        a = drc_rules.Item("Pad", "HV1", "HV", None, "V1", "Through-hole")
        b = drc_rules.Item("Pad", "GND", "GND", None, "V1", "Through-hole")
        assert self.rules.value("clearance", a, b) == 1.2

    def test_layer_and_disallow(self):
        assert self.rules.disallowed("track", drc_rules.Item("Track", "GND", "GND", "F.Cu"))
        assert not self.rules.disallowed("track", drc_rules.Item("Track", "GND", "GND", "B.Cu"))
        assert self.rules.disallowed("via", drc_rules.Item("Via", "SIG"))

    def test_unknown_function_is_skipped_and_reported(self):
        rules = drc_rules.parse(DRU)
        rules.value("clearance", drc_rules.Item("Track", "SIG"), drc_rules.Item("Pad", "X"))
        assert any("intersectsCourtyard" in s for s in rules.skipped)

    def test_unknown_side_of_an_or_does_not_sink_a_true_one(self):
        r = drc_rules.parse("(rule x (constraint clearance (min 3mm)) "
                            "(condition \"A.intersectsCourtyard('X') || A.NetName == 'N'\"))")
        assert r.value("clearance", drc_rules.Item("Track", "N"), drc_rules.Item("Pad", "M")) == 3.0


def _pad(net, name, x, y, r=0.5, group=None):
    return autoroute.Pad(net, name, x, y, S("circle", (x, y, r), (0, 1), net), group)


class TestGroups:
    def test_joined_pads_need_no_track_between_them(self):
        # A.1 and A.2 are joined by kept copper; only B.1 needs a track.
        pads = [_pad("N", "A.1", 2, 5, group=1), _pad("N", "A.2", 6, 5, group=1), _pad("N", "B.1", 14, 5)]
        r = autoroute.route((0, 0, 16, 10), pads, grid=0.5)
        assert not r.failed
        xs = sorted(x for t in r.tracks for x in (t[2], t[4]))
        assert xs[0] >= 6  # starts from A.2, the nearer end of the group

    def test_net_already_joined_is_left_alone(self):
        pads = [_pad("N", "A.1", 2, 5, group=1), _pad("N", "A.2", 6, 5, group=1)]
        assert autoroute.route((0, 0, 16, 10), pads, grid=0.5).tracks == []

    def test_a_walled_in_pad_does_not_stop_the_others(self):
        wall = [S("circle", (12, 5, 3.0), (0, 1), "W")]
        pads = [_pad("N", "A.1", 2, 2), _pad("N", "B.1", 2, 8), _pad("N", "C.1", 12, 5, r=0.3)]
        r = autoroute.route((0, 0, 20, 10), pads, wall, grid=0.5)
        assert r.failed == [("N", "C.1")]
        assert r.tracks


class TestPolicy:
    def test_layer_and_via_rules_are_kept(self):
        class FrontOnly(autoroute.Policy):
            def layer_ok(self, net, layer):
                return layer == 0

        pads = [_pad("N", "A.1", 2, 5), _pad("N", "B.1", 14, 5)]
        r = autoroute.route((0, 0, 16, 10), pads, grid=0.5, policy=FrontOnly(allow_vias=False))
        assert r.tracks and all(t[1] == 0 for t in r.tracks) and not r.vias

    def test_pairwise_clearance_detours(self):
        class Wide(autoroute.Policy):
            def clearance(self, net, shape):
                return 3.0 if shape.net == "GND" else 0.2

        gnd = S("circle", (8, 5, 0.5), (0, 1), "GND")
        pads = [_pad("N", "A.1", 2, 5), _pad("N", "B.1", 14, 5)]
        r = autoroute.route((0, 0, 16, 12), pads, [gnd], grid=0.5, layers=1, policy=Wide())
        assert not r.failed
        near = min(gnd.distance(x, y) for t in r.tracks for x, y in ((t[2], t[3]), (t[4], t[5])))
        assert near >= 3.0 - 1e-6


# --- on a real board ---------------------------------------------------------

@pytest.fixture
def board(tmp_path: Path):
    pcbnew = pytest.importorskip("pcbnew")
    mm = pcbnew.FromMM
    pcb = pcbnew.BOARD()
    for (x1, y1), (x2, y2) in (((0, 0), (40, 0)), ((40, 0), (40, 20)), ((40, 20), (0, 20)), ((0, 20), (0, 0))):
        s = pcbnew.PCB_SHAPE(pcb)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetStart(pcbnew.VECTOR2I(mm(x1), mm(y1)))
        s.SetEnd(pcbnew.VECTOR2I(mm(x2), mm(y2)))
        pcb.Add(s)
    net = pcbnew.NETINFO_ITEM(pcb, "N")
    pcb.Add(net)
    for ref, x in (("J1", 5), ("J2", 35)):
        fp = pcbnew.FOOTPRINT(pcb)
        fp.SetReference(ref)
        pcb.Add(fp)
        pad = pcbnew.PAD(fp)
        pad.SetNumber("1")
        pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
        pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
        pad.SetSize(pcbnew.VECTOR2I(mm(2), mm(2)))
        pad.SetDrillSize(pcbnew.VECTOR2I(mm(1), mm(1)))
        pad.SetLayerSet(pcbnew.PAD.PTHMask())
        fp.Add(pad)
        fp.SetPosition(pcbnew.VECTOR2I(mm(x), mm(10)))
        pad.SetNet(net)
    t = pcbnew.PCB_TRACK(pcb)
    t.SetStart(pcbnew.VECTOR2I(mm(5), mm(10)))
    t.SetEnd(pcbnew.VECTOR2I(mm(15), mm(10)))
    t.SetWidth(mm(0.5))
    t.SetLayer(pcbnew.F_Cu)
    t.SetNet(net)
    pcb.Add(t)
    path = tmp_path / "t.kicad_pcb"
    (tmp_path / "t.kicad_pro").write_text("{}")
    pcbnew.SaveBoard(str(path), pcb)
    return path


@pytest.mark.requires_kicad
def test_keep_existing_adds_only_what_is_missing(board):
    from kicad_mcp import board_edit
    out = board_edit.route(board, keep_existing=True, grid=0.5)
    assert out["taken_up"] == 0 and out["nets_failed"] == 0 and out["tracks"] >= 1
    pcbnew = pytest.importorskip("pcbnew")
    spans = [tuple(sorted((pcbnew.ToMM(t.GetStart().x), pcbnew.ToMM(t.GetEnd().x))))
             for t in pcbnew.LoadBoard(str(board)).GetTracks()]
    assert (5.0, 15.0) in spans  # the old track is still there
    # The new copper starts on the kept track, not back at J1.
    new = [s for s in spans if s != (5.0, 15.0)]
    assert new and min(s[0] for s in new) > 5.0


def _lock_first_track(path):
    pcbnew = pytest.importorskip("pcbnew")
    pcb = pcbnew.LoadBoard(str(path))
    track = next(iter(pcb.GetTracks()))
    track.SetLocked(True)
    pcbnew.SaveBoard(str(path), pcb)
    return track.m_Uuid.AsString()


@pytest.mark.requires_kicad
def test_grid_router_preserves_locked_copper(board):
    from kicad_mcp import board_edit

    uid = _lock_first_track(board)
    out = board_edit.route(board, grid=0.5)

    pcbnew = pytest.importorskip("pcbnew")
    saved = pcbnew.LoadBoard(str(board))
    assert out["applied"] and out["taken_up"] == 0
    assert any(t.m_Uuid.AsString() == uid and t.IsLocked() for t in saved.GetTracks())


def test_off_grid_kept_segment_provides_endpoints_to_join_its_island():
    from kicad_mcp import board_edit

    segment = autoroute.Shape("capsule", (11, 10, 29, 10, 0.125), (0,), "signal")
    points = board_edit._kept_points("signal", "locked-island", segment, 0.635)

    assert {(p.x, p.y, p.group) for p in points} == {
        (11, 10, "locked-island"), (29, 10, "locked-island"),
    }


def test_live_freerouting_refuses_locked_copper_before_saving(tmp_path):
    from kicad_mcp import board_edit
    from kicad_mcp.errors import ToolInputError

    def unexpected(*args, **kwargs):
        pytest.fail("a refused Freerouting run must not save a copy")

    live = SimpleNamespace(get_tracks=list, get_vias=lambda: [SimpleNamespace(locked=True)],
                           save_as=unexpected)
    with pytest.raises(ToolInputError, match="locked tracks or vias"):
        board_edit.freeroute_live(live, tmp_path / "board.kicad_pcb")


@pytest.mark.requires_kicad
def test_incomplete_grid_route_leaves_existing_copper_on_disk(board):
    from kicad_mcp import board_edit

    board.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "no new tracks" (constraint disallow track) (condition "A.NetName == \'N\'"))\n',
        encoding="utf-8",
    )
    before = board.read_bytes()
    out = board_edit.route(board, grid=0.5, allow_vias=False)

    assert out["nets_failed"] >= 1 and out["taken_up"] == 1
    assert not out["applied"]
    assert board.read_bytes() == before


@pytest.mark.requires_kicad
def test_freerouting_refuses_to_replace_locked_copper(board):
    from kicad_mcp import board_edit
    from kicad_mcp.errors import ToolInputError

    _lock_first_track(board)
    before = board.read_bytes()
    with pytest.raises(ToolInputError, match="locked tracks or vias"):
        board_edit.freeroute(board)
    assert board.read_bytes() == before


@pytest.mark.parametrize("tracks", [[], [SimpleNamespace(id=SimpleNamespace(value="x"), locked=True)]])
def test_live_route_rejects_copper_removed_or_locked_since_planning(tracks):
    from kicad_mcp import pcb_live
    from kicad_mcp.errors import ToolInputError

    events = []

    def get_tracks():
        assert events == ["begin"]
        return tracks

    live = SimpleNamespace(
        get_tracks=get_tracks, get_vias=list, get_nets=list,
        begin_commit=lambda: events.append("begin"), drop_commit=lambda commit: events.append("drop"),
    )
    with pytest.raises(ToolInputError, match="changed or was locked"):
        pcb_live.apply_route(live, ["x"], [], [])
    assert events == ["begin", "drop"]


def test_live_route_refuses_changed_board_even_without_copper_to_remove():
    from kicad_mcp import pcb_live
    from kicad_mcp.errors import ToolInputError

    events = []

    def snapshot():
        assert events == ["begin"]
        return "board with a moved pad"

    live = SimpleNamespace(
        get_as_string=snapshot, get_nets=list, create_items=lambda items: events.append("create"),
        begin_commit=lambda: events.append("begin"), drop_commit=lambda commit: events.append("drop"),
    )
    track = ("", "F.Cu", 1, 2, 3, 2, 0.25)
    with pytest.raises(ToolInputError, match="open PCB changed"):
        pcb_live.apply_route(live, [], [track], [], snapshot="original board")
    assert events == ["begin", "drop"]


@pytest.mark.requires_kicad
@pytest.mark.parametrize("can_snapshot", [True, False])
def test_live_route_applies_one_commit(board, can_snapshot):
    from kipy.board_types import Net

    from kicad_mcp import board_edit

    events = []

    def snapshot():
        events.append("snapshot")
        return board.read_text(encoding="utf-8")

    def save_copy(path, **kwargs):
        events.append("copy")
        Path(path).write_bytes(board.read_bytes())

    pcbnew = pytest.importorskip("pcbnew")
    pcb = pcbnew.LoadBoard(str(board))
    (old,) = pcb.GetTracks()
    net = Net()
    net.name = "N"
    track = SimpleNamespace(id=SimpleNamespace(value=old.m_Uuid.AsString()), locked=False)
    live = SimpleNamespace(
        save_as=save_copy, get_tracks=lambda: [track], get_vias=list, get_nets=lambda: [net],
        begin_commit=lambda: events.append("begin"), drop_commit=lambda commit: events.append("drop"),
        push_commit=lambda commit, message: events.append(message),
        remove_items=lambda items: events.append("remove"), create_items=lambda items: events.append("create"),
    )
    if can_snapshot:
        live.get_as_string = snapshot
    before = board.read_bytes()

    result = board_edit.route_live(
        live, board, nets=None, exclude=None, first=None, grid=0.5, via_cost=10.0, layer_cost=None,
        allow_vias=True, passes=None, edge_clearance=None, keep_existing=False,
    )

    assert result["applied"] and result["live"]
    preparation = ["snapshot", "copy", "begin", "snapshot"] if can_snapshot else ["copy", "begin"]
    assert events == [*preparation, "remove", "create", "Autoroute"]
    assert board.read_bytes() == before


@pytest.mark.requires_kicad
def test_add_tracks_keeps_its_live_commit_message(board, monkeypatch):
    from kipy.board_types import Net

    from kicad_mcp import server

    events = []
    net = Net()
    net.name = "N"
    live = SimpleNamespace(
        get_nets=lambda: [net], begin_commit=lambda: events.append("begin"),
        create_items=lambda items: events.append(len(items)),
        push_commit=lambda commit, message: events.append(message),
    )
    monkeypatch.setattr(server, "_live_for", lambda path: live)

    result = server.add_tracks(str(board), tracks=[
        {"net": "N", "layer": "F.Cu", "points": [[15, 10], [20, 10]], "width": 0.25},
    ])

    assert result["live"] and result["tracks_added"] == 1
    assert events == ["begin", 1, "Add tracks"]


@pytest.mark.requires_kicad
def test_incomplete_freerouting_result_leaves_the_board_on_disk(board, monkeypatch):
    from kicad_mcp import board_edit

    def incomplete(pcbnew, pcb, *args):
        pcb.Delete(next(iter(pcb.GetTracks())))
        return {"unconnected": 1, "unrouted": None, "violations": None}, []

    monkeypatch.setattr(board_edit, "_freeroute", incomplete)
    before = board.read_bytes()

    out = board_edit.freeroute(board)

    assert not out["applied"]
    assert board.read_bytes() == before


@pytest.mark.requires_kicad
def test_freerouting_counts_connections_through_refilled_copper(board, monkeypatch):
    from kicad_mcp import board_edit

    pcbnew = pytest.importorskip("pcbnew")
    pcb = pcbnew.LoadBoard(str(board))
    zone = pcbnew.ZONE(pcb)
    zone.SetLayer(pcbnew.B_Cu)
    zone.SetNet(pcb.FindNet("N"))
    zone.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
    outline = zone.Outline()
    outline.NewOutline()
    for x, y in ((2, 2), (38, 2), (38, 18), (2, 18)):
        outline.Append(pcbnew.FromMM(x), pcbnew.FromMM(y))
    pcb.Add(zone)
    pcbnew.SaveBoard(str(board), pcb)
    # The two through-hole pads are routed by the plane, so the session has no tracks.
    monkeypatch.setattr(pcbnew, "ExportSpecctraDSN", lambda *args: True)
    monkeypatch.setattr(pcbnew, "ImportSpecctraSES", lambda *args: True)
    monkeypatch.setattr(board_edit.freerouting, "run", lambda *args, **kwargs: {
        "version": "test", "unrouted": 0, "violations": 0, "seconds": 0, "log_tail": "",
    })

    result = board_edit.freeroute(board)

    assert result["tracks"] == 0
    assert result["unconnected"] == 0
    assert result["applied"]


@pytest.mark.requires_kicad
def test_rules_file_keeps_tracks_off_a_layer(board):
    from kicad_mcp import board_edit
    board.with_suffix(".kicad_dru").write_text(
        '(version 1)\n(rule "front free" (layer "F.Cu") (constraint disallow track) (condition "A.NetName == \'N\'"))\n')
    out = board_edit.route(board, grid=0.5)
    assert out["taken_up"] == 1 and out["nets_failed"] == 0 and out["custom_rules"] == 1
    pcbnew = pytest.importorskip("pcbnew")
    assert {t.GetLayer() for t in pcbnew.LoadBoard(str(board)).GetTracks()} == {pcbnew.B_Cu}


@pytest.mark.requires_kicad
def test_dry_run_writes_nothing(board):
    from kicad_mcp import board_edit
    project = board.with_suffix(".kicad_pro")
    before = board.read_bytes(), project.read_bytes()
    out = board_edit.route(board, grid=0.5, dry_run=True)
    assert out["dry_run"] and out["tracks"] >= 1
    assert out["snapshot"] == "saved_board"
    assert (board.read_bytes(), project.read_bytes()) == before


@pytest.mark.parametrize("router, saved_route", [("grid", "route"), ("freerouting", "freeroute")])
@pytest.mark.parametrize("live", [None, SimpleNamespace()])
def test_routing_preview_uses_saved_board_when_no_snapshot_is_available(
    monkeypatch, tmp_path, router, saved_route, live,
):
    from kicad_mcp import board_edit, server

    path = tmp_path / "test.kicad_pcb"
    expected = {"dry_run": True, "snapshot": "saved_board", "live": False}

    def route(board, *, dry_run, **kwargs):
        assert Path(board) == path
        assert dry_run
        return expected

    monkeypatch.setattr(board_edit, saved_route, route)
    monkeypatch.setattr(server, "_live_for", lambda path: live)
    assert server.route_board(str(path), router=router, dry_run=True) == expected


@pytest.mark.requires_kicad
@pytest.mark.parametrize("router", ["grid", "freerouting"])
def test_routing_preview_uses_unsaved_geometry_and_saved_project_settings(board, monkeypatch, router):
    from kicad_mcp import board_edit, server

    pcbnew = pytest.importorskip("pcbnew")
    open_board = pcbnew.LoadBoard(str(board))
    footprint = next(fp for fp in open_board.GetFootprints() if fp.GetReference() == "J2")
    footprint.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(35), pcbnew.FromMM(12)))
    snapshot = board.with_name("snapshot.kicad_pcb")
    pcbnew.SaveBoard(str(snapshot), open_board)
    live = SimpleNamespace(get_as_string=lambda: snapshot.read_text(encoding="utf-8"))
    monkeypatch.setattr(server, "_live_for", lambda path: live)

    project = board.with_suffix(".kicad_pro")
    original = board.read_bytes(), project.read_bytes()

    def check_snapshot(pcb):
        copy = Path(pcb.GetFileName())
        assert copy.parent != board.parent
        assert copy.with_suffix(".kicad_pro").read_bytes() == original[1]
        fp = next(fp for fp in pcb.GetFootprints() if fp.GetReference() == "J2")
        assert pcbnew.ToMM(fp.GetPosition().y) == 12

    def plan(pcbnew, pcb, *args, **kwargs):
        check_snapshot(pcb)
        return {"nets_failed": 0}, [], [], []

    def freeroute(pcbnew, pcb, *args):
        check_snapshot(pcb)
        return {"unconnected": 0, "unrouted": 0, "violations": 0}, []

    monkeypatch.setattr(board_edit, "_plan_route", plan)
    monkeypatch.setattr(board_edit, "_freeroute", freeroute)
    out = server.route_board(str(board), router=router, dry_run=True)

    assert out["snapshot"] == "live_board" and out["live"] and not out["applied"]
    assert (board.read_bytes(), project.read_bytes()) == original


@pytest.mark.requires_kicad
def test_drag_tracks_follows_the_pad(board):
    from kicad_mcp import board_edit
    out = board_edit.place_footprints(board, [{"reference": "J1", "x": 5, "y": 6}], drag_tracks=True)
    assert out["tracks_dragged"] == 1
    pcbnew = pytest.importorskip("pcbnew")
    (t,) = list(pcbnew.LoadBoard(str(board)).GetTracks())
    assert (pcbnew.ToMM(t.GetStart().x), pcbnew.ToMM(t.GetStart().y)) == (5.0, 6.0)
    assert (pcbnew.ToMM(t.GetEnd().x), pcbnew.ToMM(t.GetEnd().y)) == (15.0, 10.0)
