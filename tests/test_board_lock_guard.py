"""A board KiCad holds open is never written as a file behind its back.

On 2026-11-28 KiCad was busy opening the schematic editor, the live request
timed out, and place_footprints / unroute_board fell back to editing the
.kicad_pcb while the PCB editor still had it open.
"""

from __future__ import annotations

import pytest

from kicad_mcp import pcb_live, server
from kicad_mcp.errors import ToolInputError


@pytest.fixture
def board(tmp_path):
    p = tmp_path / "esna.kicad_pcb"
    p.write_text("(kicad_pcb (version 20240108) (generator test))\n")
    return p


def _lock(board):
    lock = board.with_name(f"~{board.name}.lck")
    lock.write_text('{"hostname":"bench","username":"user"}')
    return lock


def _no_kicad(monkeypatch, message="Could not reach KiCad: Timed out"):
    def fail():
        raise RuntimeError(message)
    monkeypatch.setattr(server.SESSION, "board", fail)


def test_no_lock_and_no_kicad_works_on_the_file(monkeypatch, board):
    _no_kicad(monkeypatch)
    assert server._live_for(str(board)) is None


def test_a_locked_board_kicad_does_not_answer_for_is_refused(monkeypatch, board):
    _no_kicad(monkeypatch)
    _lock(board)
    with pytest.raises(ToolInputError) as err:
        server._live_for(str(board))
    msg = str(err.value)
    assert "open in a KiCad PCB editor" in msg
    assert "Timed out" in msg
    assert "bench" in msg
    assert "Retry" in err.value.remedy


def test_the_open_board_is_used_live(monkeypatch, board):
    live = object()
    _lock(board)
    monkeypatch.setattr(server.SESSION, "board", lambda: live)
    monkeypatch.setattr(pcb_live, "file_path", lambda b: str(board))
    assert server._live_for(str(board)) is live


def test_another_board_in_the_editor_with_this_one_locked_is_refused(monkeypatch, board, tmp_path):
    _lock(board)
    monkeypatch.setattr(server.SESSION, "board", lambda: object())
    monkeypatch.setattr(pcb_live, "file_path", lambda b: str(tmp_path / "other.kicad_pcb"))
    with pytest.raises(ToolInputError, match="other.kicad_pcb"):
        server._live_for(str(board))


def test_another_board_in_the_editor_leaves_an_unlocked_file_to_edit(monkeypatch, board, tmp_path):
    monkeypatch.setattr(server.SESSION, "board", lambda: object())
    monkeypatch.setattr(pcb_live, "file_path", lambda b: str(tmp_path / "other.kicad_pcb"))
    assert server._live_for(str(board)) is None


def test_tools_return_the_refusal_as_data_and_leave_the_file(monkeypatch, board):
    _no_kicad(monkeypatch)
    _lock(board)
    before = board.read_text()
    out = server.unroute_board(str(board), ["X"])
    assert out["error"] == "ToolInputError"
    assert "open in a KiCad PCB editor" in out["message"]
    out = server.place_footprints(str(board), [{"reference": "R1", "x": 1, "y": 1}])
    assert out["error"] == "ToolInputError"
    assert board.read_text() == before


def test_file_only_writers_refuse_a_locked_board(board):
    _lock(board)
    out = server.set_board_outline(str(board), 0, 0, 10, 10)
    assert out["error"] == "ToolInputError"
    out = server.add_board_footprint(str(board), "MountingHole:MountingHole_3.2mm_M3", "H9", 1, 1)
    assert out["error"] == "ToolInputError"


def test_set_net_classes_refuses_a_locked_board_and_writes_nothing(board):
    project = board.with_suffix(".kicad_pro")
    project.write_text("{}\n")
    _lock(board)
    before = board.read_text()
    out = server.set_net_classes(str(board), [{"name": "HV", "track_width": 0.8, "nets": ["HV_*"]}])
    assert out["error"] == "ToolInputError"
    assert "open in a KiCad PCB editor" in out["message"]
    assert board.read_text() == before
    assert project.read_text() == "{}\n"


def test_update_from_schematic_refuses_the_locked_board_beside_it(board):
    sch = board.with_suffix(".kicad_sch")
    sch.write_text("(kicad_sch (version 20250114) (generator test))\n")
    _lock(board)
    out = server.update_board_from_schematic(str(sch))
    assert out["error"] == "ToolInputError"
    assert board.name in out["message"]
