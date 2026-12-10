"""Live commits name their document.

KiCad 10 refuses a BeginCommit without a document while more than one editor
is open (schematic and PCB side by side); kipy's BeginCommit has no field for
it, so pcb_live.begin_commit adds the header itself.
"""

from __future__ import annotations


class _FakeKicad:
    def __init__(self):
        self.sent = []

    def send(self, command, response_type):
        self.sent.append(command)
        reply = response_type()
        if "id" in response_type.DESCRIPTOR.fields_by_name:  # BeginCommitResponse; EndCommitResponse is empty
            reply.id.value = "commit-1"
        return reply


class _FakeBoard:
    def __init__(self):
        from kipy.proto.common.types import base_types_pb2

        self._kicad = _FakeKicad()
        self._doc = base_types_pb2.DocumentSpecifier()
        self._doc.type = base_types_pb2.DOCTYPE_PCB
        self._doc.board_filename = "board.kicad_pcb"


def test_begin_commit_carries_the_document_header():
    from kipy.proto.common.types import base_types_pb2

    from kicad_mcp import pcb_live

    board = _FakeBoard()
    commit = pcb_live.begin_commit(board)

    assert commit.id.value == "commit-1"
    (command,) = board._kicad.sent
    raw = command.SerializeToString()
    # field 1, length-delimited: the ItemHeader kipy's message does not declare
    assert raw[0] == (1 << 3) | 2
    header = base_types_pb2.ItemHeader()
    header.ParseFromString(raw[2:] if raw[1] < 0x80 else raw[3:])
    assert header.document.board_filename == "board.kicad_pcb"
    assert header.document.type == base_types_pb2.DOCTYPE_PCB


def _end_commit_header(command):
    """The ItemHeader in field 4 of an EndCommit kipy 0.8 does not declare."""
    from google.protobuf.internal.decoder import _DecodeVarint

    from kipy.proto.common.types import base_types_pb2

    raw = command.SerializeToString()
    pos = 0
    while pos < len(raw):
        tag, pos = _DecodeVarint(raw, pos)
        field, wire = tag >> 3, tag & 7
        if wire == 2:
            size, pos = _DecodeVarint(raw, pos)
            if field == 4:
                header = base_types_pb2.ItemHeader()
                header.ParseFromString(raw[pos:pos + size])
                return header
            pos += size
        elif wire == 0:
            _, pos = _DecodeVarint(raw, pos)
        else:  # pragma: no cover - EndCommit has no other wire types
            raise AssertionError(f"unexpected wire type {wire}")
    return None


def test_end_commit_carries_the_document_header():
    from kipy.proto.common.commands.editor_commands_pb2 import CommitAction

    from kicad_mcp import pcb_live

    board = _FakeBoard()
    commit = pcb_live.begin_commit(board)
    pcb_live.end_commit(board, commit, "Place footprints")

    end = board._kicad.sent[-1]
    assert type(end).__name__ == "EndCommit"
    assert end.id.value == "commit-1"
    assert end.action == CommitAction.CMA_COMMIT
    assert end.message == "Place footprints"
    header = _end_commit_header(end)
    assert header is not None
    assert header.document.board_filename == "board.kicad_pcb"


def test_dropping_a_commit_also_names_the_document():
    from kipy.proto.common.commands.editor_commands_pb2 import CommitAction

    from kicad_mcp import pcb_live

    board = _FakeBoard()
    commit = pcb_live.begin_commit(board)
    pcb_live.end_commit(board, commit, drop=True)

    end = board._kicad.sent[-1]
    assert end.action == CommitAction.CMA_DROP
    assert _end_commit_header(end).document.board_filename == "board.kicad_pcb"


def test_commit_helper_pushes_after_the_change():
    from kipy.proto.common.commands.editor_commands_pb2 import CommitAction

    from kicad_mcp import pcb_live

    board = _FakeBoard()
    pcb_live._commit(board, "Place footprints", lambda: None)

    begin, end = board._kicad.sent
    assert type(begin).__name__ == "BeginCommit"
    assert end.action == CommitAction.CMA_COMMIT
    assert end.message == "Place footprints"
    assert _end_commit_header(end) is not None


def test_commit_helper_drops_when_the_change_fails():
    import pytest
    from kipy.proto.common.commands.editor_commands_pb2 import CommitAction

    from kicad_mcp import pcb_live

    board = _FakeBoard()

    def change():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        pcb_live._commit(board, "Place footprints", change)
    end = board._kicad.sent[-1]
    assert end.action == CommitAction.CMA_DROP
    assert _end_commit_header(end) is not None


def test_a_stand_in_board_uses_its_own_commit_calls():
    from kicad_mcp import pcb_live

    class _StandIn:
        def __init__(self):
            self.calls = []

        def begin_commit(self):
            return "c"

        def push_commit(self, commit, message):
            self.calls.append(("push", commit, message))

        def drop_commit(self, commit):
            self.calls.append(("drop", commit))

    board = _StandIn()
    pcb_live._commit(board, "m", lambda: None)
    pcb_live.end_commit(board, "c", drop=True)
    assert board.calls == [("push", "c", "m"), ("drop", "c")]
