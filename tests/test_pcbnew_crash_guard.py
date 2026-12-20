"""pcbnew calls that segfault outside the PCB editor must raise instead.

pcbnew.WriteDRCReport dereferences NULL in a standalone process on KiCad 10.0.8,
even for an empty BOARD(). Called from run_kicad_script it killed the whole MCP
server (SIGSEGV, no reply to the request). The guard swaps it for a function
that raises a ToolInputError pointing at run_drc. These tests never call the
real function.
"""

from __future__ import annotations

import types

import pytest

from kicad_mcp import pcb_file, sandbox
from kicad_mcp.errors import ToolInputError


def _fake_pcbnew():
    def crash(*_args, **_kwargs):  # stands in for the segfaulting original
        raise AssertionError("the real WriteDRCReport was called")

    return types.SimpleNamespace(WriteDRCReport=crash, BOARD=object)


def test_the_guarded_call_raises_and_names_run_drc():
    fake = pcb_file.guard_pcbnew(_fake_pcbnew())

    with pytest.raises(ToolInputError) as err:
        fake.WriteDRCReport(object(), "out.rpt", 1, False)
    assert "run_drc" in err.value.remedy


def test_guarding_pcbnew_survives_a_wx_that_cannot_start(monkeypatch):
    """A restricted session may refuse wx its App or its config file: boards must still open."""
    def refused():
        raise PermissionError("no access")

    monkeypatch.setattr(pcb_file, "_QUIET", False)
    monkeypatch.setattr(pcb_file, "ensure_wx_app", refused)
    fake = pcb_file.guard_pcbnew(_fake_pcbnew())
    with pytest.raises(ToolInputError):
        fake.WriteDRCReport()


def test_guarding_twice_keeps_one_guard():
    fake = pcb_file.guard_pcbnew(_fake_pcbnew())
    first = fake.WriteDRCReport
    pcb_file.guard_pcbnew(fake)

    assert fake.WriteDRCReport is first


def test_a_pcbnew_without_the_function_is_left_alone():
    fake = pcb_file.guard_pcbnew(types.SimpleNamespace(BOARD=object))

    assert not hasattr(fake, "WriteDRCReport")


def test_a_script_calling_write_drc_report_gets_a_traceback_not_a_crash(monkeypatch):
    pytest.importorskip("pcbnew")
    monkeypatch.setattr(sandbox.SESSION, "connect", lambda **kwargs: None)

    out = sandbox._execute_script(
        "import pcbnew\npcbnew.WriteDRCReport(pcbnew.BOARD(), 'x.rpt', pcbnew.EDA_UNITS_MM, False)"
    )

    assert out["ok"] is False
    assert "WriteDRCReport" in out["traceback"]
    assert "run_drc" in out["traceback"]
