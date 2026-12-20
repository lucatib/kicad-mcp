"""KiCad's message boxes must not stop the server: their text goes to the log.

Outside the PCB editor a missing font or a failed wxWidgets assert opens a
modal box on the user's screen and the call never returns, holding the GIL. So
each check runs in a child process that is ended after a time limit.
"""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

pytest.importorskip("pcbnew")
pytest.importorskip("wx")

BOARD = """(kicad_pcb (version 20240108) (generator "pcbnew") (general (thickness 1.6)) (paper "A4")
  (layers (0 "F.Cu" signal) (31 "B.Cu" signal) (37 "F.SilkS" user) (44 "Edge.Cuts" user)) (net 0 "")
  (gr_text "Hello" (at 10 10 0) (layer "F.SilkS")
    (effects (font (face "No Such Font 123") (size 1 1) (thickness 0.15)))))
"""


def _child(tmp_path, code):
    board = tmp_path / "font.kicad_pcb"
    board.write_text(BOARD, encoding="utf-8")
    try:
        return subprocess.run([sys.executable, "-c", code, str(board)], stdin=subprocess.DEVNULL,
                              env={**os.environ, "KICAD_API_SOCKET": f"ipc://{tmp_path / 'no-editor.sock'}"},
                              capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired:
        pytest.fail("a message box stopped the process")


def test_a_missing_font_is_logged_and_the_board_loads(tmp_path):
    proc = _child(tmp_path, "import sys; from kicad_mcp import pcb_file\n"
                            "print('TEXTS', len(list(pcb_file.load(sys.argv[1]).GetDrawings())), flush=True)")
    assert "TEXTS 1" in proc.stdout, proc.stderr
    assert "No Such Font 123" in proc.stderr
    assert "assert" not in proc.stderr


def test_a_failed_assert_is_logged_and_the_call_returns(tmp_path):
    proc = _child(tmp_path, "from kicad_mcp import pcb_file\n"
                            "api = pcb_file._pcbnew(); via = api.PCB_VIA(api.BOARD()); via.SetWidth(500000)\n"
                            "print('WIDTH', via.GetWidth(), flush=True)")  # KiCad 10 asserts for want of a layer
    assert "WIDTH 500000" in proc.stdout, proc.stderr
    if os.name == "nt":
        assert "GetWidth called without a layer" in proc.stderr


def test_messages_from_a_worker_thread_are_logged_at_once(tmp_path):
    """The server runs its tools in worker threads, whose messages wx holds back for the main one."""
    proc = _child(tmp_path, "import sys, threading, os; from kicad_mcp import pcb_file; pcb_file._pcbnew()\n"
                            "t = threading.Thread(target=pcb_file.load, args=sys.argv[1:]); t.start(); t.join()\n"
                            "os._exit(0)")
    assert "No Such Font 123" in proc.stderr


def test_a_user_script_is_covered_too(tmp_path):
    proc = _child(tmp_path, "import sys; from kicad_mcp import sandbox\n"
                            "out = sandbox.run_script('result = len(list(pcbnew.LoadBoard(%r).GetDrawings()))'"
                            " % sys.argv[1], timeout=30)\nprint('RESULT', out.get('result'), flush=True)")
    assert "RESULT 1" in proc.stdout, proc.stdout + proc.stderr
