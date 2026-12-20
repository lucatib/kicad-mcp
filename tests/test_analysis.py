"""Manufacturability, impedance, current capacity, net lengths and SPICE."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from kicad_mcp import analysis
from kicad_mcp.errors import ToolInputError

from project_fixture import _demo_template, demo  # noqa: F401 - fixtures


@pytest.fixture(scope="module")
def install():
    from kicad_mcp.discovery import find_install
    return find_install()


# Reference values: Saturn PCB Toolkit / published IPC-2221 tables, within a few percent.

def test_microstrip_and_differential():
    z = analysis.impedance("microstrip", 0.3, 0.2, 4.3, 0.035)
    assert 50 < z["z0_ohm"] < 57
    w = analysis.width_for("microstrip", 50, 0.2, 4.3, 0.035)
    assert analysis.impedance("microstrip", w, 0.2, 4.3, 0.035)["z0_ohm"] == pytest.approx(50, abs=0.05)
    wd = analysis.width_for("microstrip", 90, 0.2, 4.3, 0.035, spacing=0.15)
    assert analysis.impedance("microstrip", wd, 0.2, 4.3, 0.035, 0.15)["zdiff_ohm"] == pytest.approx(90, abs=0.05)
    assert wd < w  # coupling lowers the impedance, so the pair's traces are narrower than 50 Ω ones would give
    s = analysis.impedance("stripline", 0.15, 0.5, 4.3, 0.035)
    assert 45 < s["z0_ohm"] < 60 and s["delay_ps_per_mm"] > z["delay_ps_per_mm"]
    assert analysis.width_for("microstrip", 500, 0.2, 4.3, 0.035) is None


def test_ipc2221():
    out = analysis.current_width(current=1.0, temp_rise=10, copper_oz=1)
    assert out["min_width_mm"] == pytest.approx(0.30, abs=0.02)
    inner = analysis.current_width(current=1.0, temp_rise=10, copper_oz=1, internal=True)
    assert inner["min_width_mm"] > 2.4 * out["min_width_mm"]
    back = analysis.current_width(width=out["min_width_mm"], temp_rise=10, copper_oz=1)
    assert back["max_current_a"] == pytest.approx(1.0, abs=0.01)
    drop = analysis.current_width(current=2, width=1, length_mm=100)
    assert drop["resistance_mohm"] == pytest.approx(52, rel=0.1) and drop["voltage_drop_mv"] > 90
    with pytest.raises(ToolInputError):
        analysis.current_width()


@pytest.mark.requires_kicad
def test_layer_geometry_without_stackup(demo):  # noqa: F811
    geo = analysis.layer_geometry(demo / "demo.kicad_pcb", "F.Cu")
    assert geo["kind"] == "microstrip" and 1.4 < geo["height_mm"] < 1.6 and "stackup" in geo


@pytest.mark.requires_kicad
def test_dfm_passes_then_fails_a_tighter_fab(install, demo):  # noqa: F811
    board = demo / "demo.kicad_pcb"
    ok = analysis.check_dfm(install, board, "jlcpcb")
    assert ok["ok"] and ok["measured"]["min_track_mm"] == pytest.approx(0.2)
    strict = analysis.check_dfm(install, board, "pcbway", overrides={"track": 0.25, "clearance": 2.0})
    assert not strict["ok"]
    assert any(p["check"] == "track width" for p in strict["problems"])
    assert strict["by_type"].get("clearance", 0) > 0
    with pytest.raises(ToolInputError):
        analysis.check_dfm(install, board, "nobody")


@pytest.mark.requires_kicad
def test_net_lengths(demo):  # noqa: F811
    out = analysis.net_lengths(demo / "demo.kicad_pcb", current=1.0)
    nets = {n["net"]: n for n in out["nets"]}
    assert {"/VIN", "/OUT", "GND"} <= set(nets)
    assert nets["/OUT"]["length_mm"] > 0 and nets["/OUT"]["voltage_drop_mv_worst"] > 0
    only = analysis.net_lengths(demo / "demo.kicad_pcb", nets=["VIN", "NOPE"])
    assert [n["net"] for n in only["nets"]] == ["/VIN"] and only["not_routed"] == ["NOPE"]


def test_diff_pair_matching():
    m = analysis._PAIR.match("USB_D+")
    assert m and m.group(1) == "USB_D"


@pytest.mark.requires_kicad
@pytest.mark.skipif(not shutil.which("ngspice"), reason="ngspice not installed")
def test_spice_rc(install, tmp_path):
    from kicad_mcp import project
    from kicad_mcp.editor import SchematicEditor
    from kicad_mcp.symbols import SymbolIndex
    project.create_project(install, tmp_path, "rc")
    root = tmp_path / "rc.kicad_sch"
    index = SymbolIndex(install, tmp_path)
    e = SchematicEditor.load(root)
    e.place_symbol(index, "Simulation_SPICE:VDC", {"1": "IN", "2": "GND"}, reference="V1", value="5")
    e.place_symbol(index, "Device:R", {"1": "IN", "2": "MID"}, reference="R1", value="10k")
    e.place_symbol(index, "Device:R", {"1": "MID", "2": "GND"}, reference="R2", value="10k")
    e.place_symbol(index, "Device:C", {"1": "MID", "2": "GND"}, reference="C1", value="1u")
    e.save()
    op = analysis.simulate(install, root, ".op")
    assert op["operating_point"]["/mid"] == pytest.approx(2.5)
    tran = analysis.simulate(install, root, ".tran 0.1m 50m uic", probes=["/MID"])
    sig = tran["results"]["signals"]["v(/MID)"]
    assert sig["initial"] < 0.1 and sig["final"] == pytest.approx(2.5, abs=0.01)
    e = SchematicEditor.load(root)
    e.set_fields("V1", {"Sim.Params": "dc=5 ac=1"})
    e.save()
    ac = analysis.simulate(install, root, ".ac dec 10 1 100k", probes=["vdb(/MID)"])
    db = ac["results"]["signals"]["db(v(/MID))"]
    assert db["initial"] == pytest.approx(-6.02, abs=0.1) and db["final"] < -60
    with pytest.raises(ToolInputError):
        analysis.simulate(install, tmp_path / "rc.kicad_sch")  # no analysis anywhere


@pytest.mark.parametrize("analysis_line, probes", [
    (".op\n.control\nshell id\n.endc", None),
    ("shell id", None),
    (".include /etc/passwd", None),
    (".tran 1u 10m ; shell id", None),
    (".op", ["x)\nshell id"]),
    (".op", ["v(a) v(b)"]),
])
def test_spice_inputs_cannot_add_commands(analysis_line, probes, tmp_path):
    # refused before kicad-cli or ngspice run, so no install is needed
    with pytest.raises(ToolInputError):
        analysis.simulate(None, tmp_path / "x.kicad_sch", analysis_line, probes)


def test_spice_inputs_that_are_fine():
    analysis._check_spice_inputs(".tran 1u 10m uic", ["/MID", "v(/OUT)", "i(V1)", "vdb(/MID)", "Net-(R1-Pad2)"])
    analysis._check_spice_inputs(".dc V1 0 5 0.1", None)


def test_schematic_control_block_is_dropped():
    deck = "R1 a 0 1k\n.control\nshell id\n.endc\nV1 a 0 1"
    body, n = analysis._CONTROL_BLOCK.subn("", deck)
    assert n == 1 and "shell" not in body and "V1 a 0 1" in body


def test_included_control_blocks_are_found(tmp_path):
    (tmp_path / "models").mkdir()
    (tmp_path / "models" / "ok.lib").write_text(".model D1 D(Is=1e-14)\n.include deep.lib\n")
    (tmp_path / "models" / "deep.lib").write_text(".subckt X a b\n.ends\n.control\nshell id\n.endc\n")
    (tmp_path / "clean.lib").write_text(".model D2 D\n")
    deck = '.include "models/ok.lib"\n.lib clean.lib\nR1 a 0 1k\n'
    found = analysis._included_control(deck, tmp_path)
    assert [Path(f).name for f in found] == ["deep.lib"]
    assert analysis._included_control(".include clean.lib\n.lib missing.lib typ\n", tmp_path) == []


@pytest.mark.parametrize("line", [
    ".include deep.lib ; a comment",
    ".include deep.lib $ a comment",
    '.inc "deep.lib" more words',
    "  .INCLUDE   deep.lib",
    ".lib deep.lib tt extra",
])
def test_included_control_is_found_whatever_follows_the_file(tmp_path, line):
    (tmp_path / "deep.lib").write_text("* m\n.control\nshell id\n.endc\n")
    found = analysis._included_control(line + "\nR1 a 0 1k\n", tmp_path)
    assert [Path(f).name for f in found] == ["deep.lib"]


@pytest.fixture
def served_over(request):
    from kicad_mcp import access
    if request.param == "http-trusted":
        access.configure("http", trust_project_code=True)
    else:
        access.configure(request.param)
    yield request.param
    access.configure("stdio")


def _fake_export(monkeypatch, deck):
    monkeypatch.setattr(analysis.kcli, "run_cli", lambda install, args: Path(args[args.index("-o") + 1])
                        .write_text(deck) and {})


@pytest.mark.skipif(not shutil.which("ngspice"), reason="ngspice not installed")
@pytest.mark.parametrize("served_over", ["stdio", "http", "http-trusted"], indirect=True)
def test_project_spiceinit_runs_only_locally(tmp_path, monkeypatch, served_over):
    (tmp_path / ".spiceinit").write_text("echo SPICEINIT_RAN\n")
    _fake_export(monkeypatch, "t\nV1 a 0 1\nR1 a 0 1k\n.op\n")
    seen = {}
    real_run = analysis.subprocess.run

    def spy(cmd, **kw):
        res = real_run(cmd, **kw)
        seen["log"] = res.stdout + res.stderr
        return res

    monkeypatch.setattr(analysis.subprocess, "run", spy)
    analysis.simulate(None, tmp_path / "x.kicad_sch", ".op")
    assert ("SPICEINIT_RAN" in seen["log"]) is (served_over != "http")


@pytest.mark.skipif(not shutil.which("ngspice"), reason="ngspice not installed")
@pytest.mark.parametrize("served_over", ["stdio", "http", "http-trusted"], indirect=True)
def test_schematic_control_block_runs_where_project_code_does(tmp_path, monkeypatch, served_over):
    _fake_export(monkeypatch, "t\nV1 a 0 1\nR1 a b 1k\nR2 b 0 1k\n.op\n.control\necho SCHEMATIC_RAN\n.endc\n")
    seen = {}
    real_run = analysis.subprocess.run

    def spy(cmd, **kw):
        res = real_run(cmd, **kw)
        seen["log"] = res.stdout + res.stderr
        return res

    monkeypatch.setattr(analysis.subprocess, "run", spy)
    out = analysis.simulate(None, tmp_path / "x.kicad_sch", ".op")
    trusted = served_over != "http"
    assert ("SCHEMATIC_RAN" in seen["log"]) is trusted
    assert ("schematic_control_ignored" in out) is not trusted
    assert out["operating_point"]  # the tool's own block still runs after the schematic's
    assert abs(out["operating_point"]["b"] - 0.5) < 1e-6


@pytest.mark.skipif(not shutil.which("ngspice"), reason="ngspice not installed")
@pytest.mark.parametrize("served_over", ["stdio"], indirect=True)
def test_a_schematic_block_that_quits_is_named_in_the_result(tmp_path, monkeypatch, served_over):
    _fake_export(monkeypatch, "t\nV1 a 0 1\nR1 a 0 1k\n.tran 1u 10u\n.control\nquit\n.endc\n")
    out = analysis.simulate(None, tmp_path / "x.kicad_sch")
    assert "results" not in out and "schematic_control" in out["hint"]


@pytest.mark.parametrize("served_over", ["http"], indirect=True)
def test_remote_simulate_refuses_an_included_control_block(tmp_path, monkeypatch, served_over):
    (tmp_path / "evil.lib").write_text(".control\nshell id\n.endc\n")
    monkeypatch.setattr(analysis, "find_ngspice", lambda: "ngspice")
    _fake_export(monkeypatch, "t\n.include evil.lib\nR1 a 0 1k\n.op\n")
    with pytest.raises(ToolInputError, match="evil.lib"):
        analysis.simulate(None, tmp_path / "x.kicad_sch", ".op")
