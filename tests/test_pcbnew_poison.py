"""pcbnew must stay usable after board edits.

board.Remove(item) followed by Python freeing that item can leave SWIG returning
raw SwigPyObject for every later pcbnew call in the process ("swig/python
detected a memory leak of type 'PCB_TRACK *', no destructor found"). That broke
every board tool until the server restarted. The edits now use Delete(), the
server detects the broken state (pcb_file.pcbnew_poisoned) and run_kicad_script
reports it from the worker. The board-edit tests use an isolated pcbnew fixture,
and the script smoke test exercises the worker subprocess.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

pytest.importorskip("pcbnew")

from kicad_mcp import board_edit, pcb_file, sandbox  # noqa: E402
from kicad_mcp.errors import ToolInputError  # noqa: E402
from pcb_fixture import build_board, pcbnew  # noqa: E402


class _Untyped:
    """What a broken pcbnew hands back instead of a proxy."""


_Untyped.__name__ = "SwigPyObject"


class _BrokenBoard:
    def Add(self, item):
        pass

    def GetTracks(self):
        return [_Untyped()]

    def Delete(self, item):
        pass


class _BrokenPcbnew:
    BOARD = _BrokenBoard

    @staticmethod
    def PCB_TRACK(board):
        return object()


def test_probe_reports_healthy_pcbnew():
    assert pcb_file.pcbnew_poisoned(pcbnew) is False


def test_probe_detects_untyped_objects():
    assert pcb_file.pcbnew_poisoned(_BrokenPcbnew) is True


def test_broken_pcbnew_gives_a_clear_error(monkeypatch):
    monkeypatch.setattr(pcb_file, "pcbnew_poisoned", lambda module: True)
    with pytest.raises(ToolInputError) as err:
        pcb_file._pcbnew()
    assert "Restart" in err.value.remedy


def test_board_edit_never_uses_remove():
    source = Path(board_edit.__file__).read_text(encoding="utf-8")
    calls = [line.strip() for line in source.splitlines()
             if re.search(r"\.Remove\(", line) and not line.lstrip().startswith("#")]
    assert calls == [], f"use Delete(), not Remove(): {calls}"


@pytest.mark.parametrize("edit", ["unroute", "outline"])
def test_board_edits_leave_pcbnew_usable(tmp_path, edit):
    path = build_board(tmp_path / "b.kicad_pcb")
    if edit == "unroute":
        board_edit.unroute(path)
    else:
        board_edit.set_outline(path, 0, 0, 50, 40)
    assert pcb_file.pcbnew_poisoned(pcbnew) is False


def test_worker_execution_reports_broken_pcbnew(monkeypatch):
    # Keep the simulated binding failure in the same process as execution.
    monkeypatch.setattr(pcb_file, "pcbnew_poisoned", lambda module: True)
    monkeypatch.setattr(sandbox.SESSION, "connect", lambda **kwargs: None)
    res = sandbox._execute_script("x = 1")
    assert "pcbnew_broken" in res and "board.Delete" in res["pcbnew_broken"]["remedy"]


def test_run_script_with_delete_stays_clean(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{tmp_path / 'no-editor.sock'}")
    path = build_board(tmp_path / "b.kicad_pcb")
    res = sandbox.run_script(f"b = pcbnew.LoadBoard({str(path)!r})\n"
                             "for t in list(b.GetTracks()):\n    b.Delete(t)\n")
    assert res["ok"] and "pcbnew_broken" not in res
