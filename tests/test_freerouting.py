"""Freerouting: finding it, checking its version, running it, and route_board with it.

The end-to-end test needs Freerouting installed (install_freerouting) and is
skipped otherwise; the rest uses a stand-in CLI.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from kicad_mcp import freerouting
from kicad_mcp.errors import ToolInputError


@pytest.fixture
def clean_env(monkeypatch, tmp_path):
    monkeypatch.delenv("KICAD_MCP_FREEROUTING", raising=False)
    monkeypatch.setenv("KICAD_MCP_FREEROUTING_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(freerouting.shutil, "which", lambda name: None)
    return tmp_path


def _managed(root: Path, version: str) -> Path:
    exe = root / version / f"freerouting-cli-{version}" / (
        "freerouting-cli.exe" if sys.platform == "win32" else "freerouting-cli")
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    return exe


def test_nothing_installed(clean_env):
    assert freerouting.find() is None
    with pytest.raises(ToolInputError, match="not installed"):
        freerouting.require()


def test_newest_managed_version_wins(clean_env):
    root = clean_env / "home"
    _managed(root, "2.5.10")
    newest = _managed(root, "2.6.0")
    _managed(root, "2.5.9")
    inst = freerouting.find()
    assert inst.source == "managed" and inst.version == "2.6.0" and inst.path == str(newest)


def test_env_variable_wins_over_managed(clean_env, monkeypatch):
    _managed(clean_env / "home", "2.6.0")
    exe = clean_env / "my-freerouting-cli-2.4.1.exe"
    exe.write_text("")
    monkeypatch.setenv("KICAD_MCP_FREEROUTING", str(exe))
    inst = freerouting.find()
    assert inst.source == "env" and inst.version == "2.4.1"


def test_env_variable_to_a_missing_file_is_an_error(clean_env, monkeypatch):
    monkeypatch.setenv("KICAD_MCP_FREEROUTING", str(clean_env / "nope.exe"))
    with pytest.raises(ToolInputError, match="not a file"):
        freerouting.find()


def test_status_compares_with_latest(clean_env, monkeypatch):
    _managed(clean_env / "home", "2.5.0")
    monkeypatch.setattr(freerouting, "latest", lambda **_: {"version": "2.6.0", "assets": {}})
    st = freerouting.status()
    assert st["installed"]["version"] == "2.5.0" and st["latest"] == "2.6.0"
    assert st["up_to_date"] is False and "install_freerouting" in st["remedy"]


def test_status_offline_still_reports_install(clean_env, monkeypatch):
    _managed(clean_env / "home", "2.6.0")

    def offline(**_):
        raise OSError("no network")
    monkeypatch.setattr(freerouting, "latest", offline)
    st = freerouting.status()
    assert st["installed"]["version"] == "2.6.0" and st["latest"] is None and "remedy" not in st


def test_checksums_parse():
    text = ("2a93b1521468a2c8f27dadd2ac891b831448968e1ab8d5d3cf390d73b7fec263  freerouting-cli-2.6.0-windows-x64.zip\n"
            "garbage line\n")
    assert freerouting._checksums(text) == {
        "freerouting-cli-2.6.0-windows-x64.zip": "2a93b1521468a2c8f27dadd2ac891b831448968e1ab8d5d3cf390d73b7fec263"}


def _fake_cli(tmp_path: Path, body: str, monkeypatch) -> None:
    script = tmp_path / "fake_cli.py"
    script.write_text(body)
    monkeypatch.setattr(freerouting, "require", lambda: freerouting.Install(
        (sys.executable, str(script)), str(script), "9.9.9", "env"))


def test_run_reads_the_summary(tmp_path, monkeypatch):
    _fake_cli(tmp_path, (
        "import sys\n"
        "args = sys.argv[1:]\n"
        "open(args[args.index('-do') + 1], 'w').write('(session x)')\n"
        "print('Auto-routing stage completed: final score: 990 (2 unrouted and 1 violations)')\n"
    ), monkeypatch)
    dsn = tmp_path / "b.dsn"
    dsn.write_text("(pcb x)")
    out = freerouting.run(dsn, tmp_path / "b.ses", passes=5, threads=2, optimize=False, timeout=60)
    assert out["unrouted"] == 2 and out["violations"] == 1 and out["version"] == "9.9.9"


def test_run_without_a_session_file_fails(tmp_path, monkeypatch):
    _fake_cli(tmp_path, "import sys\nprint('Board file has errors')\nsys.exit(3)\n", monkeypatch)
    dsn = tmp_path / "b.dsn"
    dsn.write_text("(pcb x)")
    with pytest.raises(ToolInputError, match="exit code 3"):
        freerouting.run(dsn, tmp_path / "b.ses", passes=5, threads=2, optimize=True, timeout=60)


def test_grid_only_options_are_refused():
    from kicad_mcp import board_edit
    with pytest.raises(ToolInputError, match="routes every net"):
        board_edit._check_freerouting_options({"nets": ["GND"]})


def _installed():
    try:
        return freerouting.find() is not None
    except ToolInputError:
        return False


@pytest.mark.requires_kicad
@pytest.mark.skipif(not _installed(), reason="Freerouting is not installed (install_freerouting)")
def test_route_a_board_end_to_end(tmp_path):
    pcbnew = pytest.importorskip("pcbnew")
    from kicad_mcp import board_edit
    mm = pcbnew.FromMM
    pcb = pcbnew.BOARD()
    for (x1, y1), (x2, y2) in (((0, 0), (40, 0)), ((40, 0), (40, 20)), ((40, 20), (0, 20)), ((0, 20), (0, 0))):
        s = pcbnew.PCB_SHAPE(pcb)
        s.SetShape(pcbnew.SHAPE_T_SEGMENT)
        s.SetLayer(pcbnew.Edge_Cuts)
        s.SetStart(pcbnew.VECTOR2I(mm(x1), mm(y1)))
        s.SetEnd(pcbnew.VECTOR2I(mm(x2), mm(y2)))
        pcb.Add(s)
    for name, y in (("A", 6), ("B", 14)):
        net = pcbnew.NETINFO_ITEM(pcb, name)
        pcb.Add(net)
        for ref, x in ((f"J{name}1", 5), (f"J{name}2", 35)):
            fp = pcbnew.FOOTPRINT(pcb)
            fp.SetReference(ref)
            pcb.Add(fp)
            pad = pcbnew.PAD(fp)
            pad.SetNumber("1")
            pad.SetAttribute(pcbnew.PAD_ATTRIB_PTH)
            pad.SetShape(pcbnew.PAD_SHAPE_CIRCLE)
            pad.SetSize(pcbnew.VECTOR2I(mm(2), mm(2)))
            pad.SetDrillSize(pcbnew.VECTOR2I(mm(1), mm(1)))
            pad.SetLayerSet(pcbnew.PAD.PTHMask())
            fp.Add(pad)
            fp.SetPosition(pcbnew.VECTOR2I(mm(x), mm(y)))
            pad.SetNet(net)
    path = tmp_path / "fr.kicad_pcb"
    (tmp_path / "fr.kicad_pro").write_text("{}")
    pcbnew.SaveBoard(str(path), pcb)

    out = board_edit.freeroute(path, passes=10, timeout=300)
    assert out["router"] == "freerouting" and out["tracks"] >= 2
    assert out["unconnected"] == 0
    routed = pcbnew.LoadBoard(str(path))
    assert {str(t.GetNetname()) for t in routed.GetTracks()} == {"A", "B"}


def test_freerouting_is_spawned_without_a_console_window(tmp_path, monkeypatch):
    # As kicad-cli (test_cli_spawn): no new console window, and not the MCP pipe as stdin.
    import subprocess
    seen = {}

    def fake_run(cmd, **kwargs):
        seen.update(kwargs)
        Path(cmd[cmd.index("-do") + 1]).write_text("(session x)")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(freerouting.subprocess, "run", fake_run)
    monkeypatch.setattr(freerouting, "require", lambda: freerouting.Install(
        ("freerouting-cli",), "freerouting-cli", "2.6.0", "managed"))
    freerouting.run(tmp_path / "b.dsn", tmp_path / "b.ses", passes=1, threads=1, optimize=True, timeout=10)
    assert seen["stdin"] is subprocess.DEVNULL
    if sys.platform == "win32":
        assert seen.get("creationflags", 0) & subprocess.CREATE_NO_WINDOW
