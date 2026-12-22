"""KiCad 10.0.9 cannot undo a flip and an update of one item in one commit."""

from types import SimpleNamespace

import pytest
from kipy.board_types import FootprintInstance, Pad
from kipy.geometry import Vector2
from kipy.proto.board.board_types_pb2 import BoardLayer

from kicad_mcp import pcb_live
from kicad_mcp.errors import ToolInputError

FRONT, BACK = BoardLayer.BL_F_Cu, BoardLayer.BL_B_Cu
mm = Vector2.from_xy_mm


def copy_fp(fp):
    proto = fp.proto
    return FootprintInstance(type(proto).FromString(proto.SerializeToString()))


def footprint(ref, layer, x):
    fp = FootprintInstance()
    fp.proto.id.value = "id-" + ref
    fp.reference_field.text.value = ref
    fp.layer = layer
    pad = Pad()
    pad.position = mm(1, 0)
    fp.definition.add_item(pad)
    fp.position = mm(x, 0)
    return copy_fp(fp)


class Board:
    """Return detached IPC objects. In a flip+update commit KiCad records the
    already flipped item as the state to restore on both Undo and drop.
    """

    def __init__(self, layer=FRONT):
        self.live = {ref: footprint(ref, layer, i * 10) for i, ref in enumerate(("C1", "C2", "C3"))}
        self.ends = [fp.definition.pads[0].position for fp in self.live.values()]
        self.history = []
        self.reads = self.commits = self.writes = 0
        self.after_drop = None
        self.fail_tracks = False

    def state(self):
        return ({ref: copy_fp(fp) for ref, fp in self.live.items()}, list(self.ends))

    def snapshot(self):
        return ({ref: fp.proto.SerializeToString() for ref, fp in self.live.items()},
                [(pt.x, pt.y) for pt in self.ends])

    def get_footprints(self):
        self.reads += 1
        return [copy_fp(fp) for fp in self.live.values()]

    def get_tracks(self):
        return [SimpleNamespace(index=i, start=self.ends[i], end=mm(5, 5), net=fp.definition.pads[0].net)
                for i, fp in enumerate(self.live.values())]

    def begin_commit(self):
        self.commits += 1
        self.flipped = set()
        self.original = self.state()
        return self.original

    def drop_commit(self, commit):
        self.live, self.ends = commit
        if self.after_drop:
            edit, self.after_drop = self.after_drop, None
            edit(self.live)

    def push_commit(self, commit, message):
        self.history.append(commit)

    def undo(self):
        self.live, self.ends = self.history.pop()

    def flip_items(self, items):
        self.writes += 1
        fp, = items
        ref = pcb_live._ref(fp)
        self.flipped.add(ref)
        fp.layer = BACK if fp.layer == FRONT else FRONT
        fp.definition.pads[0].position = Vector2.from_xy(fp.position.x - 1_000_000, 0)
        self.live[ref] = copy_fp(fp)
        return [copy_fp(fp)]

    def update_items(self, items):
        self.writes += 1
        if isinstance(items[0], FootprintInstance):
            fp, = items
            ref = pcb_live._ref(fp)
            if ref in self.flipped:
                self.original[0][ref] = self.live[ref]
            self.live[ref] = copy_fp(fp)
        else:
            for track in items:
                self.ends[track.index] = track.start
            if self.fail_tracks:
                raise RuntimeError("after track update")
        return items


@pytest.mark.parametrize("layer,side", [(FRONT, "back"), (BACK, "front")])
@pytest.mark.parametrize("pose,end", [
    ({}, (-1, 0)),
    ({"x": "2", "y": 3}, (1, 3)),
    ({"angle": 90}, (0, 1)),
    ({"x": 2, "y": 3, "angle": 90}, (2, 4)),
])
def test_flip_undo_and_drop(layer, side, pose, end):
    board = Board(layer)
    before = board.snapshot()
    specs = [dict(reference="C1", side=side, **pose)]
    rows, count = pcb_live.place(board, specs, drag_tracks=True)
    assert count == 1 and rows[0]["side"] == side
    fp = board.live["C1"]
    assert fp.layer == (BACK if side == "back" else FRONT)
    assert fp.position == mm(float(pose.get("x", 0)), pose.get("y", 0))
    assert fp.orientation.degrees == pose.get("angle", 0)
    assert fp.definition.pads[0].position == board.ends[0] == mm(*end)
    board.undo()
    assert board.snapshot() == before and not board.history
    board.fail_tracks = True
    with pytest.raises(RuntimeError, match="after track update"):
        pcb_live.place(board, specs, drag_tracks=True)
    assert board.snapshot() == before and not board.history


MIXED = [{"reference": "C1", "side": "back"},
         {"reference": "C2", "side": "back", "x": 12, "y": 3, "angle": 90},
         {"reference": "C3", "x": 24, "y": 1}]


def test_mixed_batch():
    board = Board()
    before = board.snapshot()
    assert pcb_live.place(board, MIXED, drag_tracks=True)[1] == 3
    assert [f.layer for f in board.live.values()] == [BACK, BACK, FRONT]
    assert board.ends == [mm(-1, 0), mm(12, 4), mm(25, 1)]
    assert [f.definition.pads[0].position for f in board.live.values()] == board.ends
    board.undo()
    assert board.snapshot() == before and not board.history
    board.fail_tracks = True
    with pytest.raises(RuntimeError, match="after track update"):
        pcb_live.place(board, MIXED, drag_tracks=True)
    assert board.snapshot() == before and not board.history


def test_combined_flip_tolerates_field_ids_and_item_order_changed_by_drop():
    board = Board()
    pad = Pad()
    pad.number = "2"
    pad.position = mm(11, 2)
    board.live["C2"].definition.add_item(pad)

    def regenerate(live):
        proto = live["C2"].proto
        for field in (proto.reference_field, proto.value_field, proto.datasheet_field, proto.description_field):
            field.text.id.value = "new-id"
        proto.definition.items.reverse()
        live["C2"] = FootprintInstance(proto)

    board.after_drop = regenerate
    rows, _ = pcb_live.place(board, MIXED)
    assert rows[1]["side"] == "back" and len(board.history) == 1
    assert len(board.live["C2"].definition.pads) == 2


@pytest.mark.parametrize("edit", [
    lambda live: setattr(live["C2"].value_field.text, "value", "operator edit"),
    lambda live: setattr(live["C3"].value_field.text, "value", "operator edit"),
    lambda live: setattr(live["C2"], "layer", BACK),  # drop did not restore the side
    lambda live: setattr(live["C1"], "position", mm(6, 7)),
    lambda live: setattr(live["C3"].definition.pads[0], "position", mm(5, 6)),
    lambda live: setattr(live["C2"].definition.pads[0].proto.id, "value", "new-pad-id"),
    lambda live: setattr(live["C3"].proto.id, "value", "replacement"),
    lambda live: live.pop("C2"),
])
def test_intervening_edit_survives_without_any_final_writes(edit):
    board = Board()
    expected = Board()
    edit(expected.live)
    board.after_drop = edit
    with pytest.raises(ToolInputError, match="changed or disappeared") as error:
        pcb_live.place(board, MIXED, drag_tracks=True)
    assert "layer" in error.value.remedy
    assert board.snapshot() == expected.snapshot()
    assert board.writes == 1 and not board.history


@pytest.mark.parametrize("key", ["x", "y", "angle"])
@pytest.mark.parametrize("value", ["bad", None, float("nan"), "inf", -float("inf")])
def test_bad_pose_precedes_scratch_commit(key, value):
    board = Board()
    with pytest.raises(ToolInputError, match="invalid placement"):
        pcb_live.place(board, [*MIXED[:2], {**MIXED[2], key: value}])
    assert board.commits == 0


def test_preflight_and_ordinary_repeated_moves():
    board = Board()
    flip = MIXED[0]
    move = {"reference": "c1", "x": 1, "y": 2}
    with pytest.raises(ValueError, match="NOREF"):
        pcb_live.place(board, [flip, {"reference": "NOREF", "angle": 90}])
    for specs in ([flip, move], [move, flip], [flip, flip]):
        with pytest.raises(ToolInputError, match="live flip"):
            pcb_live.place(board, specs)
    board.flip_items = None
    with pytest.raises(ToolInputError, match="unavailable"):
        pcb_live.place(board, MIXED)
    assert board.commits == 0
    reads = board.reads
    pcb_live.place(board, [move, dict(move, side="front")])
    assert board.reads == reads + 1 and board.commits == 1


def test_failed_scratch_flip_does_not_start_the_final_edit(monkeypatch):
    board = Board()
    flip = board.flip_items

    def fail(items):
        flip(items)
        raise RuntimeError("after flip")

    monkeypatch.setattr(board, "flip_items", fail)
    with pytest.raises(RuntimeError, match="after flip"):
        pcb_live.place(board, [{"reference": "C1", "side": "back", "angle": 90}])
    assert not board.history and board.live["C1"].layer == FRONT


@pytest.mark.parametrize("pose", [{}, {"angle": 90}])
@pytest.mark.parametrize("empty", [False, True])
def test_refused_flip_leaves_board_unchanged(monkeypatch, pose, empty):
    board = Board()
    before = board.snapshot()
    monkeypatch.setattr(board, "flip_items", lambda items: [] if empty else items)
    with pytest.raises(ToolInputError, match="could not flip C1"):
        pcb_live.place(board, [dict(reference="C1", side="back", **pose)])
    assert board.snapshot() == before and not board.history


def test_combined_edit_cannot_silently_lose_the_flip(monkeypatch):
    board = Board()
    update = board.update_items

    def ignore_side(items):
        items[0].layer = FRONT
        return update(items)

    monkeypatch.setattr(board, "update_items", ignore_side)
    with pytest.raises(ToolInputError, match="requested side"):
        pcb_live.place(board, [{"reference": "C1", "side": "back", "angle": 90}])
    assert not board.history and board.live["C1"].layer == FRONT
