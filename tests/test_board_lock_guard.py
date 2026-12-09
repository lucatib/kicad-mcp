"""File edits respect KiCad's board lock, even when IPC is unavailable."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from kicad_mcp import board_edit, notify, pcb_live, server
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


def test_the_open_board_is_used_live(monkeypatch, board):
    live = object()
    _lock(board)
    monkeypatch.setattr(server.SESSION, "board", lambda: live)
    monkeypatch.setattr(pcb_live, "file_path", lambda b: str(board))
    assert server._live_for(str(board)) is live


def test_another_board_in_the_editor_does_not_match(monkeypatch, board, tmp_path):
    _lock(board)
    monkeypatch.setattr(server.SESSION, "board", lambda: object())
    monkeypatch.setattr(pcb_live, "file_path", lambda b: str(tmp_path / "other.kicad_pcb"))
    assert server._live_for(str(board)) is None


def test_file_only_edit_refuses_an_open_board(board, alerts):
    before = board.read_bytes()
    _lock(board)
    out = server.set_board_outline(str(board), 0, 0, 10, 10)
    assert out["error"] == "ToolInputError"
    assert board.read_bytes() == before
    [(title, message)] = alerts
    assert "failed" in title.lower()
    assert board.name in message
    assert "save and close" in message.lower()


def test_unavailable_ipc_cannot_fall_back_to_writing_a_locked_board(monkeypatch, board, alerts):
    _no_kicad(monkeypatch)
    before = board.read_bytes()
    _lock(board)
    out = server.unroute_board(str(board), ["X"])
    assert out["error"] == "ToolInputError"
    assert "open in a KiCad PCB editor" in out["message"]
    assert board.read_bytes() == before
    assert len(alerts) == 1


def test_update_from_schematic_refuses_the_open_board_beside_it(monkeypatch, board, alerts):
    sch = board.with_suffix(".kicad_sch")
    sch.touch()
    before = board.read_bytes()
    monkeypatch.setattr(server, "install", lambda: None)
    _lock(board)
    out = server.update_board_from_schematic(str(sch))
    assert out["error"] == "ToolInputError"
    assert "open in a KiCad PCB editor" in out["message"]
    assert board.read_bytes() == before
    assert board.name in alerts[0][1]


@pytest.fixture
def board_alias(board):
    alias = board.with_name("alias.kicad_pcb")
    try:
        alias.symlink_to(board)
    except OSError:
        pytest.skip("the platform cannot create a symlink")
    return alias


def test_file_edit_respects_lock_at_the_board_alias(board_alias):
    _lock(board_alias)
    out = server.set_board_outline(str(board_alias), 0, 0, 10, 10)
    assert out["error"] == "ToolInputError"
    assert "alias.kicad_pcb is open" in out["message"]


def test_schematic_sync_respects_lock_at_its_board_target(monkeypatch, board, board_alias):
    sch = board_alias.with_suffix(".kicad_sch")
    sch.touch()
    _lock(board)
    monkeypatch.setattr(server, "install", lambda: None)

    out = server.update_board_from_schematic(str(sch))

    assert out["error"] == "ToolInputError"
    assert f"{board.name} is open" in out["message"]


def test_save_rechecks_lock_at_the_board_alias(board, board_alias):
    def unexpected(*args):
        pytest.fail("save must refuse the lock that appeared after load")

    _lock(board_alias)
    pcb = SimpleNamespace(BuildConnectivity=lambda: None)
    pcbnew = SimpleNamespace(SaveBoard=unexpected)
    with pytest.raises(ToolInputError, match="alias.kicad_pcb is open"):
        board_edit._save(pcbnew, pcb, board, board_alias)


def test_writing_a_closed_board_says_nothing(monkeypatch, board, alerts):
    monkeypatch.setattr(board_edit, "set_outline", _writer(board))
    assert server.set_board_outline(str(board), 0, 0, 10, 10)["board"] == str(board)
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
    assert out["dry_run"]
    assert alerts == []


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


@pytest.mark.requires_kicad
def test_new_board_sync_refusal_leaves_board_and_project_files_untouched(monkeypatch, tmp_path):
    pytest.importorskip("pcbnew")
    sch = tmp_path / "new.kicad_sch"
    sch.touch()
    target = sch.with_suffix(".kicad_pcb")
    prior = {}
    for extension in (".kicad_pro", ".kicad_prl"):
        path = sch.with_suffix(extension)
        path.write_text('{}\n', encoding="utf-8")
        prior[path] = path.read_bytes()

    def netlist(*args):
        _lock(target)
        return [], {}

    monkeypatch.setattr(board_edit, "_netlist", netlist)
    monkeypatch.setattr(board_edit, "FootprintIndex", lambda *args: None)
    monkeypatch.setattr(server, "install", lambda: None)

    result = server.update_board_from_schematic(str(sch))

    assert "open in a KiCad PCB editor" in result["message"]
    assert not target.exists()
    assert {path: path.read_bytes() for path in prior} == prior


@pytest.mark.requires_kicad
def test_new_board_sync_uses_existing_project_settings(monkeypatch, tmp_path):
    import json

    pytest.importorskip("pcbnew")
    sch = tmp_path / "new.kicad_sch"
    sch.touch()
    project = sch.with_suffix(".kicad_pro")
    project.write_text(json.dumps({"text_variables": {"REVIEW": "keep this value"}}), encoding="utf-8")
    monkeypatch.setattr(board_edit, "_netlist", lambda *args: ([], {}))
    monkeypatch.setattr(board_edit, "FootprintIndex", lambda *args: None)
    monkeypatch.setattr(server, "install", lambda: None)

    result = server.update_board_from_schematic(str(sch))

    assert result["created"]
    assert sch.with_suffix(".kicad_pcb").is_file()
    assert json.loads(project.read_text(encoding="utf-8"))["text_variables"]["REVIEW"] == "keep this value"


@pytest.mark.parametrize("router", ["grid", "freerouting"])
@pytest.mark.parametrize("dry_run", [False, True])
@pytest.mark.requires_kicad
def test_public_router_checks_late_alias_locks_and_allows_saved_preview(monkeypatch, tmp_path, router, dry_run):
    pytest.importorskip("pcbnew")
    from pcb_fixture import build_board

    target = build_board(tmp_path / "board.kicad_pcb")
    alias = target.with_name("alias.kicad_pcb")
    try:
        alias.symlink_to(target)
    except OSError:
        pytest.skip("the platform cannot create a symlink")
    _no_kicad(monkeypatch)
    if dry_run:
        _lock(alias)
    project = target.with_suffix(".kicad_pro")
    before = target.read_bytes(), project.read_bytes() if project.exists() else None

    def grid_plan(pcbnew, board, *args, **kwargs):
        if not dry_run:
            _lock(alias)
        return {"nets_failed": 0}, [], [], list(board.GetTracks())[:1]

    def freerouting_plan(*args, **kwargs):
        if not dry_run:
            _lock(alias)
        return {"unconnected": 0, "unrouted": 0, "violations": 0}, []

    monkeypatch.setattr(board_edit, "_plan_route", grid_plan)
    monkeypatch.setattr(board_edit, "_freeroute", freerouting_plan)
    result = server.route_board(str(alias), router=router, dry_run=dry_run)

    if dry_run:
        assert result["dry_run"]
    else:
        assert "alias.kicad_pcb is open" in result["message"]
    assert (target.read_bytes(), project.read_bytes() if project.exists() else None) == before
