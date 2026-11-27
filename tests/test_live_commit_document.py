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
        reply.id.value = "commit-1"
        return reply


class _FakeBoard:
    def __init__(self):
        from kipy.proto.common.types import base_types_pb2

        self._kicad = _FakeKicad()
        self._doc = base_types_pb2.DocumentSpecifier()
        self._doc.type = base_types_pb2.DOCTYPE_PCB
        self._doc.board_filename = "esna.kicad_pcb"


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
    assert header.document.board_filename == "esna.kicad_pcb"
    assert header.document.type == base_types_pb2.DOCTYPE_PCB


def test_commit_helper_pushes_after_the_change():
    from kicad_mcp import pcb_live

    board = _FakeBoard()
    pushed = []
    board.push_commit = lambda commit, message: pushed.append((commit.id.value, message))
    board.drop_commit = lambda commit: pushed.append(("dropped", commit.id.value))

    pcb_live._commit(board, "Place footprints", lambda: None)
    assert pushed == [("commit-1", "Place footprints")]
