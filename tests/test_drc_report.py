"""run_drc returns a parsed summary, not a slice of raw JSON.

On a dense board the first 20,000 characters of the report covered ~22
clearance violations and cut off mid-object; the 22 invalid_outline errors
further down never reached the caller. Counts over the whole report, plus a
filterable list, keep every kind of violation visible.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from kicad_mcp import cli, server, sexpr
from kicad_mcp.discovery import find_install
from kicad_mcp.symbols import SymbolIndex
from pcb_fixture import build_board, pcbnew


def _violation(kind, severity="error"):
    return {
        "description": kind,
        "items": [{"description": "x", "pos": {"x": 1.0, "y": 2.0}, "uuid": "u"}],
        "severity": severity,
        "type": kind,
    }


REPORT = {
    "kicad_version": "10.0.6",
    "violations": [_violation("clearance") for _ in range(1300)]
    + [_violation("invalid_outline") for _ in range(22)]
    + [_violation("silk_over_copper", "warning") for _ in range(34)],
    "unconnected_items": [_violation("unconnected_items")] * 5,
    "schematic_parity": [_violation("missing_footprint", "warning")] * 2,
}


def test_counts_cover_the_whole_report():
    out = cli.summarize_drc_report(REPORT)

    assert out["violation_count"] == 1356
    assert out["counts_by_type"]["invalid_outline"] == 22
    assert out["counts_by_type"]["clearance"] == 1300
    assert out["counts_by_severity"] == {"error": 1322, "warning": 34}
    assert out["unconnected_count"] == 5
    assert out["schematic_parity_count"] == 2


def test_violations_filter_by_type_and_cap():
    out = cli.summarize_drc_report(REPORT, violation_type="invalid_outline", limit=10)

    assert out["matching"] == 22
    assert len(out["violations"]) == 10
    assert {v["type"] for v in out["violations"]} == {"invalid_outline"}
    assert out["truncated"] is True


def test_violations_filter_by_severity():
    out = cli.summarize_drc_report(REPORT, severity="warning", limit=100)

    assert out["matching"] == 34
    assert "truncated" not in out


def test_type_filter_takes_globs():
    out = cli.summarize_drc_report(REPORT, violation_type="invalid_*")

    assert out["matching"] == 22


@pytest.mark.parametrize("schematic_parity", [False, True])
def test_run_drc_distinguishes_requested_parity(monkeypatch, tmp_path, schematic_parity):
    path = tmp_path / "board.kicad_pcb"
    path.touch()
    path.with_suffix(".kicad_sch").write_text("(kicad_sch (version 20250114))")

    def run(install, args):
        if args[:3] == ["sch", "export", "netlist"]:
            assert schematic_parity
            Path(args[args.index("-o") + 1]).write_text("(export)", encoding="utf-8")
            return {"returncode": 0}
        assert ("--schematic-parity" in args) is schematic_parity
        Path(args[args.index("-o") + 1]).write_text(json.dumps(REPORT), encoding="utf-8")
        return {"returncode": 0}

    monkeypatch.setattr(cli, "run_cli", run)
    out = cli.pcb_drc(None, path, schematic_parity=schematic_parity)

    assert out["schematic_parity_count"] == (2 if schematic_parity else None)
    assert json.loads(Path(out["report_file"]).read_text(encoding="utf-8")) == REPORT


def test_run_drc_without_a_matching_schematic_reports_no_parity_result(monkeypatch, tmp_path):
    path = tmp_path / "board.kicad_pcb"
    path.touch()
    (tmp_path / "different.kicad_sch").touch()

    def run(install, args):
        assert "--schematic-parity" not in args
        fresh = Path(args[args.index("-o") + 1])
        fresh.write_text(json.dumps({**REPORT, "schematic_parity": []}), encoding="utf-8")
        return {"returncode": 0, "stdout": f"Saved DRC Report to {fresh}"}

    monkeypatch.setattr(cli, "run_cli", run)
    output = tmp_path / "new" / "report.json"
    out = cli.pcb_drc(None, path, output=output, schematic_parity=True)

    assert out["schematic_parity_count"] is None
    assert "No schematic" in out["schematic_parity_error"]
    assert out["violation_count"] == len(REPORT["violations"])
    assert out["report_file"] == str(output)
    assert out["stdout"] == f"Saved DRC Report to {output}"
    assert output.is_file()


@pytest.mark.parametrize("returncode", [0, 3])
def test_run_drc_never_returns_an_old_report(monkeypatch, tmp_path, returncode):
    path = tmp_path / "board.kicad_pcb"
    path.touch()
    old = path.with_suffix(".drc.json")
    old.write_text(json.dumps(REPORT), encoding="utf-8")
    monkeypatch.setattr(cli, "run_cli", lambda install, args: {"returncode": returncode})

    out = cli.pcb_drc(None, path)

    assert out["returncode"] == returncode
    assert out["report_file"] is None
    assert "violation_count" not in out
    assert ("report_error" in out) is (returncode == 0)
    assert json.loads(old.read_text(encoding="utf-8")) == REPORT


@pytest.mark.slow  # kicad-cli run: run with -m slow
@pytest.mark.requires_kicad
def test_run_drc_on_a_board_with_a_broken_outline_reports_it(tmp_path):
    path = build_board(tmp_path / "b.kicad_pcb")
    board = pcbnew.LoadBoard(str(path))
    edge = next(d for d in board.GetDrawings()
                if d.GetLayer() == pcbnew.Edge_Cuts and d.GetShape() == pcbnew.SHAPE_T_SEGMENT)
    board.Remove(edge)
    pcbnew.SaveBoard(str(path), board)

    out = server.run_drc(str(path))

    assert out["counts_by_type"].get("invalid_outline", 0) >= 1
    assert "report" not in out  # no raw text slice
    assert out["report_file"].endswith(".drc.json")


@pytest.mark.parametrize("problem", ["missing_child", "legacy_root", "invalid_sheet_position"])
@pytest.mark.requires_kicad
def test_without_complete_modern_hierarchy_real_kicad_still_reports_board_drc(tmp_path, problem):
    path = build_board(tmp_path / "board.kicad_pcb")
    if problem == "missing_child":
        path.with_suffix(".kicad_sch").write_text(
            '(kicad_sch (version 20250114) (sheet (property "Sheetfile" "child.kicad_sch")))',
            encoding="utf-8",
        )
        expected = "child.kicad_sch"
    elif problem == "invalid_sheet_position":
        path.with_suffix(".kicad_sch").write_text(
            '(kicad_sch (version 20250114) (sheet (at oops 30) (property "Sheetfile" "child.kicad_sch")))',
            encoding="utf-8",
        )
        expected = "Invalid sheet in board.kicad_sch"
    else:
        path.with_suffix(".sch").write_text("EESchema Schematic File Version 4", encoding="utf-8")
        expected = "modern"

    result = server.run_drc(str(path), schematic_parity=True)

    assert result["returncode"] == 0
    assert result["report_file"]
    assert result["schematic_parity_count"] is None
    assert expected in result["schematic_parity_error"]


@pytest.mark.slow
@pytest.mark.requires_kicad
def test_parity_checks_child_with_kicad_before_reporting_a_count(tmp_path):
    from test_hierarchy import RES, _edit, _project

    root, child, _, _ = _project(tmp_path)
    _edit(child, lambda editor: editor.place_symbol(SymbolIndex(find_install()), RES, {}, reference="R1"))
    board = root.with_suffix(".kicad_pcb")
    pcbnew.SaveBoard(str(board), pcbnew.CreateEmptyBoard())

    working = server.run_drc(str(board), schematic_parity=True)
    assert working["schematic_parity_count"] == 1
    assert working["violation_count"] > 0

    original = sexpr.parse(child.read_text(encoding="utf-8"))
    version = sexpr.child(original, "version")
    saved_version = version[1]
    version[1] = 20990101
    child.write_text(sexpr.dumps(original), encoding="utf-8")
    future = server.run_drc(str(board), schematic_parity=True)
    assert future["schematic_parity_count"] is None
    assert child.name in future["schematic_parity_error"]
    assert future["violation_count"] == working["violation_count"]

    version[1] = saved_version
    resistor = sexpr.child(original, "symbol")
    sexpr.child(resistor, "at")[1] = sexpr.Sym("oops")
    child.write_text(sexpr.dumps(original), encoding="utf-8")
    malformed = server.run_drc(str(board), schematic_parity=True)
    assert malformed["schematic_parity_count"] is None
    assert child.name in malformed["schematic_parity_error"]
    assert malformed["violation_count"] == working["violation_count"]


@pytest.mark.skipif(os.name != "posix", reason="POSIX mode bits")
def test_drc_keeps_existing_private_report_mode(monkeypatch, tmp_path):
    path = tmp_path / "board.kicad_pcb"
    path.touch()
    output = path.with_suffix(".drc.json")
    output.write_text("previous", encoding="utf-8")
    output.chmod(0o600)

    def run(install, args):
        Path(args[args.index("-o") + 1]).write_text(json.dumps(REPORT), encoding="utf-8")
        return {"returncode": 0}

    monkeypatch.setattr(cli, "run_cli", run)
    result = cli.pcb_drc(None, path)

    assert result["report_file"] == str(output)
    assert output.stat().st_mode & 0o777 == 0o600


def test_failed_parity_retries_board_only_with_separate_staging(monkeypatch, tmp_path):
    path = tmp_path / "board.kicad_pcb"
    path.touch()
    schematic = path.with_suffix(".kicad_sch")
    schematic.write_text("(kicad_sch (version 20250114))", encoding="utf-8")
    outputs = []

    def run(install, args):
        fresh = Path(args[args.index("-o") + 1])
        if args[:3] == ["sch", "export", "netlist"]:
            fresh.write_text("(export)", encoding="utf-8")
            return {"returncode": 0}
        outputs.append(fresh)
        if "--schematic-parity" in args:
            schematic.write_text("(kicad_sch (version 99999999))", encoding="utf-8")
            fresh.write_text("incomplete report", encoding="utf-8")
            return {"returncode": 255}
        fresh.write_text(json.dumps(REPORT), encoding="utf-8")
        return {"returncode": 0}

    monkeypatch.setattr(cli, "run_cli", run)
    result = cli.pcb_drc(None, path, output=path.with_name("board-only.drc.json"),
                         schematic_parity=True)

    assert len(outputs) == 2 and outputs[0] != outputs[1]
    assert result["report_file"]
    assert result["schematic_parity_count"] is None
    assert "exit 255" in result["schematic_parity_error"]
