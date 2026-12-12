"""Finishing a board and checking revisions: teardrops, length tuning, interactive BOM, revision diff.

All on the demo project (see project_fixture): real files, read back with
pcbnew and checked with KiCad's own DRC.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from kicad_mcp import cli as kcli
from kicad_mcp import finishing, ibom, pcb_file, revdiff
from kicad_mcp.errors import ToolInputError

from project_fixture import demo, _demo_template  # noqa: F401 - fixtures

pytestmark = pytest.mark.requires_kicad


@pytest.fixture(scope="module")
def install():
    from kicad_mcp.discovery import find_install
    return find_install()


def _drc_errors(install, board):
    report = kcli.pcb_drc(install, board)
    return [v for v in report.get("violations", []) if v.get("severity") == "error"], report


def _length(board, net):
    pcbnew = pcb_file._pcbnew()
    with pcb_file._LOCK:
        b = pcbnew.LoadBoard(str(board))
        return finishing.net_length(pcbnew, b, b.FindNet(net).GetNetCode())


def test_teardrops_are_kicad_teardrops_and_drc_clean(install, demo):
    board = demo / "demo.kicad_pcb"
    r = finishing.add_teardrops(board, include=["via", "pth", "smd"])
    assert r["teardrops"] > 0 and r["recognised_by_kicad"] == r["teardrops"]
    text = board.read_text(encoding="utf-8")
    assert len(re.findall(r"\(teardrop\s+\(type padvia\)", text)) == r["teardrops"]
    assert finishing.MARK not in text
    # again: replaced, not doubled
    again = finishing.add_teardrops(board, include=["via", "pth", "smd"])
    assert again["replaced"] == r["teardrops"] and again["teardrops"] == r["teardrops"]
    errors, _ = _drc_errors(install, board)
    assert errors == []
    gone = finishing.remove_teardrops(board)
    assert gone["removed"] == r["teardrops"]
    assert not re.findall(r"\(attr\s+\(teardrop", board.read_text(encoding="utf-8"))


def test_teardrops_reject_unknown_kinds(demo):
    with pytest.raises(ToolInputError, match="unknown"):
        finishing.add_teardrops(demo / "demo.kicad_pcb", include=["blind"])


def test_tune_length_reaches_the_target_without_drc_errors(install, demo):
    board = demo / "demo.kicad_pcb"
    before = _length(board, "GND")
    target = before + 8
    plan = finishing.tune_length(board, "GND", target_length=target)
    assert plan["result"]["meanders"] and abs(plan["result"]["length_after_mm"] - target) <= 0.05
    finishing.apply_tuning(plan)
    assert abs(_length(board, "GND") - target) <= 0.05
    errors, report = _drc_errors(install, board)
    assert errors == [] and not report.get("unconnected_items")


def test_tune_length_does_not_shorten(demo):
    r = finishing.tune_length(demo / "demo.kicad_pcb", "/OUT", target_length=1.0)
    assert "tracks" not in r and r["added_mm"] == 0 and "cannot shorten" in r["note"]


def test_tune_length_needs_one_target(demo):
    with pytest.raises(ToolInputError):
        finishing.tune_length(demo / "demo.kicad_pcb", "GND")


def test_interactive_bom_is_self_contained(install, demo, tmp_path):
    out = tmp_path / "ibom.html"
    r = ibom.interactive_bom(install, demo / "demo.kicad_pcb", out)
    assert r["bom_source"] == "schematic" and r["parts"] == 3 and r["dnp"] == 1   # R2 is DNP
    page = out.read_text(encoding="utf-8")
    assert "http://" not in page.replace("http://www.w3.org/2000/svg", "")
    assert "<script src" not in page and "<link" not in page
    data = json.loads(re.search(r"const D=(\{.*?\});const B", page, re.S).group(1))
    refs = {r for line in data["lines"] for r in line["references"]}
    assert refs == {"J1", "R1", "C1"}
    fps = {fp["ref"]: fp for fp in data["board"]["footprints"]}
    assert fps["J1"]["pads"] and any(p["h"] for p in fps["J1"]["pads"])    # through-hole: drilled
    assert data["board"]["edges"]


def _git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                   check=True, capture_output=True, stdin=subprocess.DEVNULL)


@pytest.mark.skipif(not shutil.which("git"), reason="needs git")
def test_diff_against_git_revision(install, demo, tmp_path):
    repo = tmp_path / "repo"
    shutil.copytree(demo, repo / "hw")
    _git(repo, "init", "-q")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "v1")
    sch = repo / "hw" / "demo.kicad_sch"
    text = sch.read_text(encoding="utf-8")
    assert '"Value" "10k"' in text
    sch.write_text(text.replace('"Value" "10k"', '"Value" "22k"', 1), encoding="utf-8")
    finishing.apply_tuning(finishing.tune_length(repo / "hw" / "demo.kicad_pcb", "GND",
                                                 target_length=_length(repo / "hw" / "demo.kicad_pcb", "GND") + 5))
    r = revdiff.diff_revisions(install, repo / "hw", "HEAD", tmp_path / "out")
    assert r["changed"]
    assert r["schematic"]["components_changed"] == [{"ref": "R1", "field": "value", "from": "10k", "to": "22k"}]
    assert [x["net"] for x in r["board"]["routing_changed"]] == ["GND"]
    assert not r["board"]["footprints_moved"]
    top = r["board_visual"]["top"]
    assert top["added_px"] > 0 and top["changed_areas"]
    assert r["schematic_visual"]["root"]["added_px"] > 0
    assert (tmp_path / "out" / "diff.html").is_file() and (tmp_path / "out" / "board_top.png").is_file()


def test_diff_of_identical_boards_is_empty(install, demo, tmp_path):
    other = tmp_path / "same"
    shutil.copytree(demo, other)
    r = revdiff.diff_revisions(install, demo / "demo.kicad_pcb", str(other / "demo.kicad_pcb"),
                               tmp_path / "out", visual=True)
    assert not r["changed"]
    assert all(v["added_px"] == 0 and v["removed_px"] == 0 for v in r["board_visual"].values())


def test_board_diff_logic():
    fp = lambda ref, x, **kw: {"ref": ref, "value": "1k", "footprint": "R_0603", "x": x, "y": 0.0,  # noqa: E731
                               "rot": 0.0, "side": "F", **kw}
    base = {"footprints": {"a": fp("R1", 0.0), "b": fp("R2", 5.0)}, "nets": {}, "net_names": ["N1"],
            "copper_layers": 2, "size_mm": [10, 10], "zones": 0, "tracks": 0, "vias": 0}
    new = json.loads(json.dumps(base))
    new["footprints"]["a"] = fp("R10", 1.0, rot=90.0)
    new["footprints"]["c"] = fp("C1", 9.0)
    del new["footprints"]["b"]
    new["net_names"] = ["N2"]
    d = revdiff.diff_boards(base, new)
    assert d["footprints_renumbered"] == [{"from": "R1", "to": "R10"}]
    assert d["footprints_moved"][0]["rotation"] == [0.0, 90.0]
    assert [f["ref"] for f in d["footprints_added"]] == ["C1"]
    assert [f["ref"] for f in d["footprints_removed"]] == ["R2"]
    assert d["nets_added"] == ["N2"] and d["nets_removed"] == ["N1"]


def test_schematic_diff_finds_renames_and_moved_pins():
    comp = lambda v: {"value": v, "footprint": "R", "part": "R", "fields": {}}  # noqa: E731
    old = {"components": {"R1": comp("1k"), "R2": comp("1k")},
           "nets": {"A": {("R1", "1"), ("R2", "1")}, "B": {("R1", "2")}, "C": {("R2", "2")}}}
    new = {"components": {"R1": comp("1k"), "R2": comp("1k")},
           "nets": {"VIN": {("R1", "1"), ("R2", "1")}, "B": {("R1", "2"), ("R2", "2")}}}
    d = revdiff.diff_schematics(old, new)
    assert d["nets_renamed"] == [{"from": "A", "to": "VIN"}]
    assert d["nets_removed"] == ["C"] and d["nets_added"] == []
    assert d["pins_moved_to_other_net"] == [{"pin": "R2.2", "from": "C", "to": "B"}]
