"""A track KiCad refuses is an error, not a success.

KiCad 10 answers CreateItems with IRS_OK even when it refuses an item: the
refusal is only in that item's own status, and the item comes back as sent.
kipy's Board.create_items drops the statuses, so pcb_live reads them itself.
"""

from __future__ import annotations

import pytest

kipy = pytest.importorskip("kipy")


class _Kicad:
    """Answers as KiCad does, refusing the items at the positions in `refused`."""

    def __init__(self, refused=(), lost=0):
        self.refused, self.lost, self.sent = set(refused), lost, []

    def send(self, command, response_type):
        from kipy.proto.common.commands.editor_commands_pb2 import ItemStatusCode

        self.sent.append(command)
        reply = response_type()
        if response_type.__name__ == "BeginCommitResponse":
            reply.id.value = "commit-1"
        elif response_type.__name__ == "CreateItemsResponse":
            for i, item in enumerate(command.items[: len(command.items) - self.lost]):
                result = reply.created_items.add()
                result.item.CopyFrom(item)  # echoed, refused or not
                if i in self.refused:
                    result.status.code = ItemStatusCode.ISC_INVALID_DATA
                    result.status.error_message = "attempted to add item with no overlapping layers with the board"
                else:
                    result.status.code = ItemStatusCode.ISC_OK
        return reply


class _Board:
    def __init__(self, **kicad):
        from kipy.proto.common.types import base_types_pb2

        self._kicad = _Kicad(**kicad)
        self._doc = base_types_pb2.DocumentSpecifier()
        self._doc.type = base_types_pb2.DOCTYPE_PCB
        self._doc.board_filename = "board.kicad_pcb"

    def get_nets(self):
        return []

    def create_items(self, items):
        raise AssertionError("Board.create_items hides refusals")


TRACKS = [("", "F.Cu", 0, 0, 1, 0, 0.25), ("", "In1.Cu", 1, 0, 2, 0, 0.25)]
VIAS = [("", 2, 0, 0.6, 0.3)]


def _ends(board):
    from kipy.proto.common.commands.editor_commands_pb2 import CommitAction

    return [CommitAction.Name(c.action) for c in board._kicad.sent if type(c).__name__ == "EndCommit"]


def test_accepted_items_are_committed():
    from kicad_mcp import pcb_live

    board = _Board()
    pcb_live.apply_route(board, [], TRACKS, VIAS)

    (create,) = [c for c in board._kicad.sent if type(c).__name__ == "CreateItems"]
    assert len(create.items) == 3
    assert create.header.document.board_filename == "board.kicad_pcb"
    assert _ends(board) == ["CMA_COMMIT"]


@pytest.mark.parametrize("refused, named", [([1], "track segment 2 on In1.Cu"), ([2], "via 1 at (2, 0)")])
def test_a_refused_item_drops_the_whole_commit(refused, named):
    from kicad_mcp import pcb_live
    from kicad_mcp.errors import ToolInputError

    board = _Board(refused=refused)
    with pytest.raises(ToolInputError) as err:
        pcb_live.apply_route(board, [], TRACKS, VIAS)

    assert named in err.value.message and "no overlapping layers" in err.value.message
    assert _ends(board) == ["CMA_DROP"]


def test_a_missing_result_drops_the_commit_too():
    from kicad_mcp import pcb_live
    from kicad_mcp.errors import ToolInputError

    board = _Board(lost=1)
    with pytest.raises(ToolInputError, match="2 of 3"):
        pcb_live.apply_route(board, [], TRACKS, VIAS)

    assert _ends(board) == ["CMA_DROP"]
