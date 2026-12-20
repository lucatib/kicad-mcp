"""kicad-cli outputs come from this run, or are not reported at all."""
import json
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_mcp import cli
from kicad_mcp.discovery import find_install

INSTALL = SimpleNamespace(cli_path="kicad-cli")
REPORT = {"violations": [{"type": "clearance", "severity": "error", "items": []}],
          "unconnected_items": [], "schematic_parity": []}


def fake_cli(monkeypatch, write=None):
    """Replace kicad-cli: `write(path)` plays the file it would write to its -o argument."""
    calls = []

    def run(install, args, timeout=0):
        calls.append(args)
        out = Path(args[args.index("-o") + 1])
        if write:
            write(out)
        return {"returncode": 0 if write else 1, "stdout": "", "stderr": "" if write else "boom"}

    monkeypatch.setattr(cli, "run_cli", run)
    return calls


def board(tmp_path, name="main"):
    b = tmp_path / f"{name}.kicad_pcb"
    b.write_text("(kicad_pcb)")
    return b


def test_failed_drc_does_not_return_the_previous_report(tmp_path, monkeypatch):
    b = board(tmp_path)
    old = b.with_suffix(".drc.json")
    old.write_text(json.dumps(REPORT))
    fake_cli(monkeypatch, write=None)
    out = cli.pcb_drc(INSTALL, b)
    assert out["report_file"] is None and "earlier run" in out["note"]
    assert "violation_count" not in out and "counts" not in out
    assert json.loads(old.read_text()) == REPORT  # left as it was
    assert list(tmp_path.glob("*.part*")) == []


def test_a_report_that_is_not_drc_json_is_not_published(tmp_path, monkeypatch):
    b = board(tmp_path)
    fake_cli(monkeypatch, write=lambda p: p.write_text("not json"))
    assert cli.pcb_drc(INSTALL, b)["report_file"] is None
    assert not b.with_suffix(".drc.json").exists()


def test_successful_drc_replaces_the_report(tmp_path, monkeypatch):
    b = board(tmp_path)
    b.with_suffix(".drc.json").write_text("{}")
    fake_cli(monkeypatch, write=lambda p: p.write_text(json.dumps(REPORT)))
    out = cli.pcb_drc(INSTALL, b)
    assert out["report_file"] == str(b.with_suffix(".drc.json"))
    assert json.loads(b.with_suffix(".drc.json").read_text()) == REPORT
    assert list(tmp_path.glob("*.part*")) == []


def _sheet(path: Path, children=()):
    sheets = "".join(f'(sheet (uuid "u{i}") (property "Sheetfile" "{c}"))' for i, c in enumerate(children))
    path.write_text(f'(kicad_sch (version 20250114) (uuid "root-{path.stem}") {sheets})')


def _drc_call(calls):
    return next(c for c in calls if c[:2] == ["pcb", "drc"])


def test_parity_is_unavailable_when_a_child_sheet_cannot_load(tmp_path, monkeypatch):
    b = board(tmp_path)
    _sheet(b.with_suffix(".kicad_sch"), children=["power.kicad_sch", "io.kicad_sch"])
    _sheet(tmp_path / "power.kicad_sch")
    (tmp_path / "io.kicad_sch").write_text("(kicad_sch (unbalanced")
    calls = fake_cli(monkeypatch, write=lambda p: p.write_text(json.dumps(REPORT)))
    out = cli.pcb_drc(INSTALL, b, schematic_parity=True)
    assert "--schematic-parity" not in _drc_call(calls)  # board DRC still runs
    assert out["schematic_parity_count"] is None
    assert out["schematic_parity_unavailable"]["sheets"] == [str(tmp_path / "io.kicad_sch")]


def test_parity_is_unavailable_when_kicad_refuses_a_sheet_that_parses(tmp_path, monkeypatch):
    """A newer format or invalid content parses as s-expressions, but kicad-cli
    cannot load it, skips it, and counts the rest as a clean comparison."""
    b = board(tmp_path)
    _sheet(b.with_suffix(".kicad_sch"), children=["power.kicad_sch", "io.kicad_sch"])
    _sheet(tmp_path / "power.kicad_sch")
    (tmp_path / "io.kicad_sch").write_text('(kicad_sch (version 20990101) (uuid "x"))')
    calls = []

    def run(install, args, timeout=0):
        calls.append(args)
        if args[:3] == ["sch", "export", "netlist"] and args[-1].endswith("io.kicad_sch"):
            return {"returncode": 3, "stdout": "Failed to load schematic", "stderr": ""}
        Path(args[args.index("-o") + 1]).write_text(json.dumps(REPORT))
        return {"returncode": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(cli, "run_cli", run)
    out = cli.pcb_drc(INSTALL, b, schematic_parity=True)
    assert "--schematic-parity" not in _drc_call(calls)
    assert out["schematic_parity_count"] is None
    assert out["schematic_parity_unavailable"]["sheets"] == [str(tmp_path / "io.kicad_sch")]
    assert "cannot load" in out["schematic_parity_unavailable"]["reason"]


def test_drc_gate_blocks_when_parity_cannot_run(tmp_path, monkeypatch):
    from kicad_mcp import fab
    b = board(tmp_path)
    _sheet(b.with_suffix(".kicad_sch"), children=["io.kicad_sch"])
    (tmp_path / "io.kicad_sch").write_text("(kicad_sch (unbalanced")
    clean = {"violations": [], "unconnected_items": [], "schematic_parity": []}
    fake_cli(monkeypatch, write=lambda p: p.write_text(json.dumps(clean)))
    monkeypatch.setattr(fab.tempfile, "tempdir", str(tmp_path))
    before = set(tmp_path.iterdir())
    gate = fab.drc_gate(INSTALL, b)
    assert set(tmp_path.iterdir()) == before
    assert gate["ok"] is False
    assert gate["parity_unavailable"]["sheets"] == [str(tmp_path / "io.kicad_sch")]


@pytest.mark.skipif(os.name == "nt", reason="POSIX permission bits")
def test_rerun_keeps_the_report_permissions(tmp_path, monkeypatch):
    b = board(tmp_path)
    report = b.with_suffix(".drc.json")
    report.write_text("{}")
    report.chmod(0o600)
    fake_cli(monkeypatch, write=lambda p: p.write_text(json.dumps(REPORT)))
    old = os.umask(0o022)
    try:
        cli.pcb_drc(INSTALL, b)
    finally:
        os.umask(old)
    assert stat.S_IMODE(report.stat().st_mode) == 0o600
    assert json.loads(report.read_text()) == REPORT


def test_parity_is_unavailable_without_a_schematic(tmp_path, monkeypatch):
    b = board(tmp_path)
    fake_cli(monkeypatch, write=lambda p: p.write_text(json.dumps(REPORT)))
    out = cli.pcb_drc(INSTALL, b, schematic_parity=True)
    assert out["schematic_parity_count"] is None
    assert "missing" in out["schematic_parity_unavailable"]["reason"]


def test_parity_runs_when_every_sheet_loads(tmp_path, monkeypatch):
    b = board(tmp_path)
    _sheet(b.with_suffix(".kicad_sch"), children=["power.kicad_sch"])
    _sheet(tmp_path / "power.kicad_sch")
    calls = fake_cli(monkeypatch, write=lambda p: p.write_text(json.dumps(REPORT)))
    out = cli.pcb_drc(INSTALL, b, schematic_parity=True)
    assert "--schematic-parity" in _drc_call(calls)
    assert out["schematic_parity_count"] == 0 and "schematic_parity_unavailable" not in out


@pytest.mark.requires_kicad
@pytest.mark.slow
@pytest.mark.parametrize("child_state", ["valid", "missing", "newer", "malformed"])
def test_native_drc_reports_when_parity_cannot_check_a_child_sheet(tmp_path, child_state):
    """KiCad can skip a broken child and still emit a clean parity array."""
    fixture = Path(__file__).parent / "fixtures" / "drc_parity"
    folder = shutil.copytree(fixture, tmp_path.resolve() / "drc_parity")
    child = folder / "sub.kicad_sch"
    if child_state == "missing":
        child.unlink()
    elif child_state in ("newer", "malformed"):
        # KiCad checks the format version on sheets whose header includes
        # generator_version. Keep that field in the newer-format case.
        old, new = {
            "newer": ("(version 20260306)", "(version 20990101)"),
            "malformed": ("(at 190.5 101.6 0)", "(at oops 101.6 0)"),
        }[child_state]
        contents = child.read_text(encoding="utf-8")
        assert old in contents
        child.write_text(contents.replace(old, new, 1), encoding="utf-8")

    out = cli.pcb_drc(find_install(), folder / "proj.kicad_pcb", schematic_parity=True)

    # The board has no outline so the report must still contain a DRC finding
    # even when the schematic cannot be compared.
    assert out["returncode"] == 0
    assert out["counts_by_type"]["invalid_outline"] == 1
    assert out["report_file"] == str(folder / "proj.drc.json")
    if child_state == "valid":
        assert out["schematic_parity_count"] == 1  # R1 is absent from the board
        assert "schematic_parity_unavailable" not in out
    else:
        assert out["schematic_parity_count"] is None
        assert out["schematic_parity_unavailable"]["sheets"] == [str(child)]


def test_boards_with_the_same_name_get_their_own_render(tmp_path, monkeypatch):
    (tmp_path / "a").mkdir(), (tmp_path / "b").mkdir()
    a, b = board(tmp_path / "a"), board(tmp_path / "b")
    fake_cli(monkeypatch, write=lambda p: p.write_bytes(b"\x89PNG"))
    ra, rb = cli.render_pcb(INSTALL, a), cli.render_pcb(INSTALL, b)
    assert ra["output_file"] and rb["output_file"] and ra["output_file"] != rb["output_file"]


def test_failed_render_does_not_return_an_earlier_image(tmp_path, monkeypatch):
    b = board(tmp_path)
    fake_cli(monkeypatch, write=lambda p: p.write_bytes(b"\x89PNG"))
    first = cli.render_pcb(INSTALL, b)["output_file"]
    assert first and Path(first).is_file()
    fake_cli(monkeypatch, write=None)
    again = cli.render_pcb(INSTALL, b)
    assert again["output_file"] is None and "not from this run" in again["note"]


@pytest.mark.parametrize("suffix", [".png", ".jpg"])
def test_staged_render_keeps_the_extension_kicad_cli_reads(tmp_path, monkeypatch, suffix):
    b = board(tmp_path)
    calls = fake_cli(monkeypatch, write=lambda p: p.write_bytes(b"img"))
    out = cli.render_pcb(INSTALL, b, output=tmp_path / f"view{suffix}")
    staged = Path(calls[0][calls[0].index("-o") + 1])
    assert staged.suffix == suffix and staged.parent == tmp_path
    assert out["output_file"] == str(tmp_path / f"view{suffix}")


def test_failed_erc_netlist_and_bom_do_not_return_earlier_files(tmp_path, monkeypatch):
    sch = tmp_path / "main.kicad_sch"
    sch.write_text('(kicad_sch (version 20250114) (uuid "r"))')
    for name in ("main.erc.rpt", "main.net.xml", "bom.csv"):
        (tmp_path / name).write_text("old")
    fake_cli(monkeypatch, write=None)
    assert cli.run_erc(INSTALL, sch)["report_file"] is None
    assert cli.export_netlist(INSTALL, sch)["output_file"] is None
    monkeypatch.setattr(cli, "_fix_bom_references", lambda *a, **k: [])
    assert cli.export_bom(INSTALL, sch, tmp_path / "bom.csv")["output_file"] is None
    assert all((tmp_path / n).read_text() == "old" for n in ("main.erc.rpt", "main.net.xml", "bom.csv"))
    assert list(tmp_path.glob("*.part*")) == []


def test_pcb_export_reports_only_a_file_this_run_wrote(tmp_path, monkeypatch):
    from kicad_mcp import fab
    b = board(tmp_path)
    out = tmp_path / "board.step"
    out.write_text("old export")
    monkeypatch.setattr(fab, "_known_options", lambda *a: frozenset({"force"}))
    fake_cli(monkeypatch, write=None)
    monkeypatch.setattr(fab.kcli, "run_cli", cli.run_cli)
    assert fab.export_pcb(INSTALL, b, "step", out)["output_file"] is None
    fake_cli(monkeypatch, write=lambda p: p.write_text("new export, longer"))
    monkeypatch.setattr(fab.kcli, "run_cli", cli.run_cli)
    assert fab.export_pcb(INSTALL, b, "step", out)["output_file"] == str(out)
