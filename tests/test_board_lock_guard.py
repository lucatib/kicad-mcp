"""A board KiCad holds open is written anyway, and the person at the PC is told to reload it.

On 2026-11-28 KiCad was busy opening the schematic editor, the live request
timed out, and place_footprints / unroute_board fell back to editing the
.kicad_pcb while the PCB editor still had it open, without a word. Writing the
file is wanted; doing it silently is not. Failed edits are announced too.
"""

from __future__ import annotations

import pytest

from kicad_mcp import board_edit, notify, pcb_live, server
from kicad_mcp.errors import ToolInputError


@pytest.fixture
def board(tmp_path):
    p = tmp_path / "board.kicad_pcb"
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


@pytest.fixture
def alerts(monkeypatch):
    seen = []

    def show(title, message):
        seen.append((title, message))
        return True

    monkeypatch.setattr(notify, "show", show)
    return seen


def _writer(board):
    """Stands in for a board_edit writer: changes the file as pcbnew would."""
    def write(*args, **kwargs):
        board.write_text("(kicad_pcb changed)\n")
        return {"board": str(board)}
    return write


def test_no_lock_and_no_kicad_works_on_the_file(monkeypatch, board):
    _no_kicad(monkeypatch)
    assert server._live_for(str(board)) is None


def test_a_locked_board_kicad_does_not_answer_for_is_edited_as_a_file(monkeypatch, board):
    _no_kicad(monkeypatch)
    _lock(board)
    assert server._live_for(str(board)) is None


def test_the_open_board_is_used_live(monkeypatch, board):
    live = object()
    _lock(board)
    monkeypatch.setattr(server.SESSION, "board", lambda: live)
    monkeypatch.setattr(pcb_live, "file_path", lambda b: str(board))
    assert server._live_for(str(board)) is live


def test_another_board_in_the_editor_leaves_this_file_to_edit(monkeypatch, board, tmp_path):
    _lock(board)
    monkeypatch.setattr(server.SESSION, "board", lambda: object())
    monkeypatch.setattr(pcb_live, "file_path", lambda b: str(tmp_path / "other.kicad_pcb"))
    assert server._live_for(str(board)) is None


def test_writing_an_open_board_asks_the_user_to_reload(monkeypatch, board, alerts):
    monkeypatch.setattr(board_edit, "set_outline", _writer(board))
    _lock(board)
    out = server.set_board_outline(str(board), 0, 0, 10, 10)
    assert board.read_text() == "(kicad_pcb changed)\n"
    [(title, message)] = alerts
    assert "reload" in title.lower()
    assert board.name in message
    assert "File > Revert" in message
    assert "Do not save" in message
    assert out["kicad_reload"] == {"message": message, "alert_shown": True}


def test_a_fallback_to_the_file_asks_the_user_to_reload(monkeypatch, board, alerts):
    _no_kicad(monkeypatch)
    monkeypatch.setattr(board_edit, "unroute", _writer(board))
    _lock(board)
    out = server.unroute_board(str(board), ["X"])
    assert "kicad_reload" in out
    assert len(alerts) == 1


def test_update_from_schematic_writes_the_open_board_beside_it(monkeypatch, board, alerts):
    sch = board.with_suffix(".kicad_sch")
    monkeypatch.setattr(server, "install", lambda: None)
    monkeypatch.setattr(board_edit, "update_from_schematic", _writer(board))
    _lock(board)
    out = server.update_board_from_schematic(str(sch))
    assert "kicad_reload" in out
    assert board.name in alerts[0][1]


def test_writing_a_closed_board_says_nothing(monkeypatch, board, alerts):
    monkeypatch.setattr(board_edit, "set_outline", _writer(board))
    out = server.set_board_outline(str(board), 0, 0, 10, 10)
    assert "kicad_reload" not in out
    assert alerts == []


def test_a_live_edit_says_nothing(monkeypatch, board, alerts):
    _lock(board)
    monkeypatch.setattr(server.SESSION, "board", lambda: object())
    monkeypatch.setattr(pcb_live, "file_path", lambda b: str(board))
    monkeypatch.setattr(pcb_live, "unroute", lambda live, nets: 3)
    assert server.unroute_board(str(board))["live"] is True
    assert alerts == []


def test_a_dry_run_says_nothing(monkeypatch, board, alerts):
    _no_kicad(monkeypatch)
    _lock(board)
    monkeypatch.setattr(board_edit, "route", lambda *a, **k: {"dry_run": True})
    out = server.route_board(str(board), dry_run=True)
    assert "kicad_reload" not in out
    assert alerts == []


@pytest.mark.parametrize("router,saved_route", [("grid", "route"), ("freerouting", "freeroute")])
@pytest.mark.parametrize("applied", [False, True])
def test_only_a_saved_route_asks_the_user_to_reload(monkeypatch, board, alerts, router, saved_route, applied):
    _no_kicad(monkeypatch)
    _lock(board)

    def route(*args, **kwargs):
        if applied:
            _writer(board)()
        return {"applied": applied}

    monkeypatch.setattr(board_edit, saved_route, route)
    out = server.route_board(str(board), router=router)

    assert out["applied"] is applied
    assert ("kicad_reload" in out) is applied
    assert len(alerts) == int(applied)


def test_a_failed_edit_alerts_the_user(monkeypatch, board, alerts):
    def fail(*args, **kwargs):
        raise ToolInputError("The board has no outline.")
    monkeypatch.setattr(board_edit, "set_outline", fail)
    out = server.set_board_outline(str(board), 0, 0, 10, 10)
    assert out["error"] == "ToolInputError"
    [(title, message)] = alerts
    assert "failed" in title.lower()
    assert board.name in message
    assert "set_board_outline" in message
    assert "The board has no outline." in message


def test_a_failed_dry_run_says_nothing(monkeypatch, board, alerts):
    _no_kicad(monkeypatch)

    def fail(*args, **kwargs):
        raise ToolInputError("No net on the board matches.")
    monkeypatch.setattr(board_edit, "route", fail)
    assert server.route_board(str(board), dry_run=True)["error"] == "ToolInputError"
    assert alerts == []


def test_set_net_classes_still_refuses_an_open_board_and_alerts(board, alerts):
    project = board.with_suffix(".kicad_pro")
    project.write_text("{}\n")
    _lock(board)
    before = board.read_text()
    out = server.set_net_classes(str(board), [{"name": "HV", "track_width": 0.8, "nets": ["HV_*"]}])
    assert out["error"] == "ToolInputError"
    assert "open in a KiCad PCB editor" in out["message"]
    assert board.read_text() == before
    assert project.read_text() == "{}\n"
    assert "open in a KiCad PCB editor" in alerts[0][1]
