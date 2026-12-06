"""pcbnew plotting from run_kicad_script must not hang the server.

Without a wx.App, PLOT_CONTROLLER.OpenPlotfile blocks forever on KiCad 10.0.8
(main thread or worker alike) while holding the GIL, so run_script's timeout
never fires and the whole MCP server stops answering. guard_pcbnew creates the
process's wx.App before any script runs.

Each check runs in a child process: a regression hangs, and a hung pcbnew call
cannot be interrupted in-process.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest

pytest.importorskip("pcbnew")

_CHILD = textwrap.dedent(
    r"""
    import os, sys
    from kicad_mcp import sandbox
    sandbox.SESSION.connect = lambda: None
    sandbox.SESSION.board = lambda: None
    out_dir = sys.argv[1]
    code = f'''
    import os
    b = pcbnew.BOARD()
    t = pcbnew.PCB_TEXT(b); t.SetText("X"); t.SetLayer(pcbnew.F_SilkS); b.Add(t)
    pc = pcbnew.PLOT_CONTROLLER(b)
    pc.GetPlotOptions().SetOutputDirectory({out_dir!r})
    pc.OpenPlotfile("silk", pcbnew.PLOT_FORMAT_GERBER, "silk")
    pc.SetLayer(pcbnew.F_SilkS); pc.PlotLayer(); pc.ClosePlot()
    result = sorted(os.listdir({out_dir!r}))
    '''
    out = sandbox.run_script(code, timeout=30)
    print("RESULT", out.get("ok"), out.get("result"), out.get("traceback", ""), flush=True)
    os._exit(0)
    """
)


def test_a_script_can_plot_gerbers_without_hanging(tmp_path):
    proc = subprocess.run([sys.executable, "-c", _CHILD, str(tmp_path)],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=90)

    assert "RESULT True" in proc.stdout, proc.stdout + proc.stderr
    assert any(p.suffix == ".gbr" for p in tmp_path.iterdir())
