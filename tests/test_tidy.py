"""schematic_audit: the sheet's ugly spots, found and measured."""

from __future__ import annotations

import pytest

from kicad_mcp import tidy
from kicad_mcp.editor import SchematicEditor

from tidy_fixtures import amplikt88, audit_sheet, index, install, netlist  # noqa: F401 - fixtures

pytestmark = pytest.mark.requires_kicad


def _audit(install, index, path, **kwargs):
    editor = SchematicEditor.load(path)
    geom = tidy.SheetGeometry.load(editor, index, netlist(install, path))
    return tidy.audit(geom, **kwargs)


@pytest.fixture
def sheet(install, index, tmp_path):
    return audit_sheet(install, index, tmp_path / "a.kicad_sch")


def test_crossing_of_two_nets_is_counted(install, index, sheet):
    res = _audit(install, index, sheet)
    assert res["totals"]["crossings"] == 1
    assert set(res["crossings"][0]["nets"]) == {"/A", "/B"}
    assert res["crossings"][0]["at"] == [63.5, 63.5]


def test_crossing_outside_the_region_is_left_out_but_counted(install, index, sheet):
    res = _audit(install, index, sheet, region=(200, 150, 280, 200))
    assert res["crossings"] == [] and res["totals"]["crossings"] == 1


def test_detour_is_reported(install, index, sheet):
    res = _audit(install, index, sheet)
    worst = res["long_wires"][0]
    assert worst["net"] == "/D" and worst["detour"] > 1.5
    assert worst["length_mm"] == pytest.approx(30.48, abs=0.01)


def test_label_join_within_reach(install, index, sheet):
    res = _audit(install, index, sheet)
    assert [j["net"] for j in res["label_joins"]] == ["/L"]
    assert res["label_joins"][0]["reach_mm"] == pytest.approx(20.32, abs=0.1)


def test_far_part_ranks_first(install, index, sheet):
    res = _audit(install, index, sheet)
    assert res["far_parts"][0]["reference"] == "R9"


def test_totals(install, index, sheet):
    totals = _audit(install, index, sheet)["totals"]
    assert totals["local_labels"] == 6  # A, B, D on wires; L twice; D on R9
    assert totals["label_joined_nets"] == 2  # L, and D reaching R9


def test_amplikt88_driver(install, index, amplikt88):
    res = _audit(install, index, amplikt88 / "amplikt88.kicad_sch", region=(160, 90, 240, 145))
    assert any(set(c["nets"]) == {"/LTP_A1", "/LTP_K"} for c in res["crossings"])
    assert "/LTP_K" in [j["net"] for j in res["label_joins"]]
