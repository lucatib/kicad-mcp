"""A server whose source changed on disk after it started says so.

The install is editable: a rebase under a running server left it on old code
that still poisoned pcbnew, with the fix already in the repo.
"""

from __future__ import annotations

import os

from kicad_mcp import freshness, server
from kicad_mcp.errors import ToolInputError


def _package(tmp_path):
    pkg = tmp_path / "pkg"
    (pkg / "sub").mkdir(parents=True)
    (pkg / "a.py").write_text("x = 1\n")
    (pkg / "sub" / "b.py").write_text("y = 2\n")
    (pkg / "notes.txt").write_text("not code\n")
    return pkg


def _touch_later(path):
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))


def test_snapshot_lists_only_python_files(tmp_path):
    pkg = _package(tmp_path)
    assert set(freshness.snapshot(pkg)) == {"a.py", "sub/b.py"}


def test_unchanged_code_reports_nothing(tmp_path):
    pkg = _package(tmp_path)
    loaded = freshness.snapshot(pkg)
    assert freshness.report(loaded, pkg) is None


def test_changed_added_and_removed_files_are_reported(tmp_path):
    pkg = _package(tmp_path)
    loaded = freshness.snapshot(pkg)
    _touch_later(pkg / "a.py")
    (pkg / "c.py").write_text("z = 3\n")
    (pkg / "sub" / "b.py").unlink()

    out = freshness.report(loaded, pkg)
    assert out["changed"] == ["a.py"]
    assert out["added"] == ["c.py"]
    assert out["removed"] == ["sub/b.py"]
    assert "3 source file(s)" in out["message"]
    assert "Restart" in out["remedy"]


def test_a_non_python_change_is_not_stale(tmp_path):
    pkg = _package(tmp_path)
    loaded = freshness.snapshot(pkg)
    _touch_later(pkg / "notes.txt")
    assert freshness.report(loaded, pkg) is None


def test_status_is_current_for_a_fresh_snapshot(monkeypatch):
    monkeypatch.setattr(freshness, "LOADED", freshness.snapshot())
    status = freshness.status()
    assert status["code"] == "current"
    assert "stale" not in status
    assert status["started"]


def test_status_is_stale_when_the_loaded_snapshot_differs(monkeypatch):
    loaded = freshness.snapshot()
    name = next(iter(loaded))
    loaded[name] -= 1
    monkeypatch.setattr(freshness, "LOADED", loaded)
    status = freshness.status()
    assert status["code"] == "stale"
    assert status["stale"]["changed"] == [name]


def test_tool_errors_carry_the_stale_hint(monkeypatch):
    @server.tool_result
    def failing():
        raise ToolInputError("boom", remedy="do something")

    monkeypatch.setattr(freshness, "report", lambda *a, **k: {"message": "old code", "remedy": "restart"})
    out = failing()
    assert out["stale_server"]["message"] == "old code"

    monkeypatch.setattr(freshness, "report", lambda *a, **k: None)
    assert "stale_server" not in failing()


def test_unexpected_errors_carry_the_stale_hint_too(monkeypatch):
    @server.tool_result
    def failing():
        raise RuntimeError("unexpected")

    monkeypatch.setattr(freshness, "report", lambda *a, **k: {"message": "old code", "remedy": "restart"})
    out = failing()
    assert out["error"] == "RuntimeError"
    assert out["stale_server"]["remedy"] == "restart"


def test_a_broken_freshness_check_never_hides_the_error(monkeypatch):
    @server.tool_result
    def failing():
        raise ToolInputError("boom")

    def broken(*a, **k):
        raise OSError("disk gone")

    monkeypatch.setattr(freshness, "report", broken)
    out = failing()
    assert out["message"] == "boom"
    assert "stale_server" not in out

def test_manufacturing_blocks_changed_track_with_same_count(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    board = tmp_path / "board.kicad_pcb"
    saved = "(kicad_pcb (segment (start 1 1) (end 2 2)))"
    board.write_text(saved)
    editor = SimpleNamespace(save_as=lambda path, **_: Path(path).write_text(
        saved.replace("(end 2 2)", "(end 3 3)")))
    monkeypatch.setattr(server, "_live_for", lambda _: editor)
    out = server.export_manufacturing(str(board))
    assert out["error"] == "ToolInputError"
    assert "unsaved changes" in out["message"]
    assert board.read_text() == saved

def test_manufacturing_warns_when_locked_board_editor_is_unreachable(tmp_path, monkeypatch):
    # A lock with no reachable editor (IPC off, or left by a crash) must not block production.
    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb)")
    board.with_name("~board.kicad_pcb.lck").touch()
    monkeypatch.setattr(server, "_live_for", lambda _: None)
    monkeypatch.setattr(server, "install", lambda: None)
    monkeypatch.setattr(server.fab, "manufacturing_package", lambda *a, **k: {"ok": True})
    result = server.export_manufacturing(str(board))
    assert result["ok"] and "could not be checked" in result["warning"]
    board.with_name("~board.kicad_pcb.lck").unlink()
    assert "warning" not in server.export_manufacturing(str(board))


class _Live:
    def __init__(self, text=None, fail=False):
        self.text, self.fail = text, fail

    def get_as_string(self):
        if self.fail:
            raise RuntimeError("no such API in this KiCad")
        return self.text


def test_unsaved_changes_compares_the_whole_board(tmp_path, monkeypatch):
    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb (version 1))")
    monkeypatch.setattr(server, "_live_for", lambda _: _Live("(kicad_pcb (version 1))"))
    assert server._unsaved_changes(str(board)) == []
    monkeypatch.setattr(server, "_live_for", lambda _: _Live("(kicad_pcb (version 2))"))
    assert server._unsaved_changes(str(board))


def test_unsaved_changes_falls_back_when_no_snapshot(tmp_path, monkeypatch):
    board = tmp_path / "board.kicad_pcb"
    board.write_text("(kicad_pcb)")
    monkeypatch.setattr(server, "_live_for", lambda _: _Live(fail=True))
    monkeypatch.setattr(server, "_unsaved_by_footprints", lambda live, b: ["R1 moved"])
    assert server._unsaved_changes(str(board)) == ["R1 moved"]


def test_unsaved_changes_ignores_per_footprint_version_fields(tmp_path, monkeypatch):
    # get_as_string writes version and generator inside every footprint; the saved file does not.
    board = tmp_path / "board.kicad_pcb"
    board.write_text('(kicad_pcb (version 20260206) (generator "pcbnew") '
                     '(footprint "R" (layer "F.Cu") (at 10 10)))')
    snapshot = ('(kicad_pcb (version 20260206) (generator "pcbnew") (footprint "R" (version 20260206) '
                '(generator "pcbnew") (generator_version "10.0") (layer "F.Cu") (at 10 10)))')
    monkeypatch.setattr(server, "_live_for", lambda _: _Live(snapshot))
    assert server._unsaved_changes(str(board)) == []
    monkeypatch.setattr(server, "_live_for", lambda _: _Live(snapshot.replace("(at 10 10)", "(at 12 10)")))
    assert server._unsaved_changes(str(board))
