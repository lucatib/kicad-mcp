"""Fixture maps in the production package: which test points, how each is reached, what stays uncovered."""
import csv
import shutil
import zipfile
from pathlib import Path

import pytest

from kicad_mcp import fab, server as s
from kicad_mcp.errors import ToolInputError

from test_fixture import make_board

pytestmark = pytest.mark.requires_kicad


def export(board, **kw):
    return fab.manufacturing_package(s.install(), board, check_drc=False, assembly=False,
                                     schematic_pdf=False, **kw)


def read(path):
    with open(path, encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def placed(tmp_path, second="B.Cu", **kw):
    board = make_board(tmp_path, second)
    result = s.place_bottom_test_points(str(board), apply=True, **kw)
    assert result.get("applied"), result
    return board, result


@pytest.fixture(scope="module")
def fixture_board(tmp_path_factory):
    return placed(tmp_path_factory.mktemp("placed"))


@pytest.fixture(scope="module")
def fixture_package(fixture_board):
    board, plan = fixture_board
    return plan, export(board)


@pytest.fixture
def isolated_board(fixture_board, tmp_path):
    board, _ = fixture_board
    for name in (board.name, "fp-lib-table", "fixture.kicad_pro"):
        shutil.copyfile(board.parent / name, tmp_path / name)
    return tmp_path / board.name


@pytest.fixture(scope="module")
def flying_board(tmp_path_factory):
    return placed(tmp_path_factory.mktemp("flying"), pitch_mm=40)


@pytest.mark.xdist_group("fixture_package")
def test_package_includes_the_fixture_files(fixture_package):
    plan, out = fixture_package
    names = set(zipfile.ZipFile(out["files"]["zip"]).namelist())
    for want in ("fixture_punti_test.csv", "fixture_copertura_test.csv", "fixture_mappa_fixture.pdf",
                 "fixture.d356"):
        assert f"fabrication/fixture/{want}" in names, want
    rows = {r["Riferimento"]: r for r in read(out["files"]["fixture_points"])}
    assert set(rows) == {site["reference"] for site in plan["sites"]}
    for site in plan["sites"]:
        row = rows[site["reference"]]
        assert row["Rete"] == site["net"]
        # same axes as the position file and the Gerbers: Y up
        assert (float(row["X (mm)"]), float(row["Y (mm)"])) == (site["x"], -site["y"])
        assert (row["Lato"], float(row["Diametro (mm)"]), row["Accesso"]) == ("Bottom", 1.0, "bed_of_nails")
    assert out["fixture"]["bed_of_nails"]["coverage_percent"] == 100
    assert Path(out["files"]["fixture_map"]).read_bytes().startswith(b"%PDF")
    assert "TP1" in Path(out["files"]["fixture_netlist"]).read_text()


def test_board_without_test_points_gets_no_fixture_folder(tmp_path):
    board = make_board(tmp_path)
    stale = tmp_path / "fabrication/fixture/old.csv"
    stale.parent.mkdir(parents=True)
    stale.write_text("old")
    out = export(board)
    assert "fixture" not in out and not stale.parent.exists()
    with pytest.raises(ToolInputError, match="test point"):
        export(board, fixture=True)


@pytest.mark.xdist_group("fixture_package")
def test_fixture_false_skips_it(tmp_path, isolated_board):
    board = isolated_board
    out = export(board, fixture=False)
    assert "fixture" not in out and not (tmp_path / "fabrication/fixture").exists()


@pytest.mark.xdist_group("fixture_flying")
def test_points_too_close_for_the_nail_pitch_are_left_to_flying_probes(flying_board):
    board, plan = flying_board
    assert plan["bed_of_nails"] == plan["bottom_flying"] == 1
    out = export(board, fixture={"pitch_mm": 40})
    access = {r["Riferimento"]: r["Accesso"] for r in read(out["files"]["fixture_points"])}
    assert access == {x["reference"]: "flying_probe" if x["probe"] == "flying" else "bed_of_nails"
                      for x in plan["sites"]}
    assert out["fixture"]["bed_of_nails"]["coverage_percent"] == 50
    assert out["fixture"]["flying_probe"]["coverage_percent"] == 100


def test_top_points_never_count_for_the_bottom_bed(tmp_path):
    board, _ = placed(tmp_path, "F.Cu", allow_top=True)
    out = export(board, language="en")
    assert out["files"]["fixture_points"].endswith("fixture_test_points.csv")
    sides = {r["Net"]: (r["Side"], r["Access"]) for r in read(out["files"]["fixture_points"])}
    assert sides == {"A": ("Bottom", "bed_of_nails"), "B": ("Top", "flying_probe")}
    assert out["fixture"]["bed_of_nails"]["uncovered"] == ["B"]
    assert out["fixture"]["flying_probe"]["uncovered"] == []


def test_uncovered_nets_are_reported_by_name(tmp_path):
    board, _ = placed(tmp_path, nets=["A"])
    out = export(board)
    rows = {r["Rete"]: r for r in read(out["files"]["fixture_coverage"])}
    assert rows["A"]["Letto d'aghi"] == rows["A"]["Sonde mobili"] == "TP1"
    assert rows["B"]["Letto d'aghi"] == rows["B"]["Sonde mobili"] == ""
    assert out["fixture"]["flying_probe"]["uncovered"] == ["B"]
    assert any("B" in w and "test point" in w for w in out["warnings"])


def test_a_pad_under_solder_mask_is_not_a_contact(tmp_path):
    board, _ = placed(tmp_path, nets=["A"])
    text = board.read_text(encoding="utf-8")
    assert '(layers "B.Cu" "B.Mask")' in text
    board.write_text(text.replace('(layers "B.Cu" "B.Mask")', '(layers "B.Cu")'), encoding="utf-8")
    out = export(board)
    row, = read(out["files"]["fixture_points"])
    assert (row["Accesso"], row["Motivo"]) == ("none", "solder mask")
    assert out["fixture"]["flying_probe"]["covered"] == 0


@pytest.mark.xdist_group("fixture_package")
def test_unknown_criterion_is_refused(tmp_path, isolated_board):
    board = isolated_board
    with pytest.raises(ToolInputError, match="pitch"):
        export(board, fixture={"pitch": 2})


@pytest.mark.xdist_group("fixture_package")
def test_tool_passes_the_criteria(tmp_path, isolated_board):
    board = isolated_board
    out = s.export_manufacturing(str(board), check_drc=False, assembly=False, fixture={"edge_mm": 19.9})
    assert out["fixture"]["criteria"]["edge_mm"] == 19.9, out
    assert out["fixture"]["bed_of_nails"]["covered"] == 0
    assert out["fixture"]["flying_probe"]["covered"] == 2


@pytest.mark.xdist_group("fixture_package")
def test_nail_size_follows_the_distance_to_the_next_nail(fixture_package):
    plan, out = fixture_package
    a, b = plan["sites"]
    gap = ((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2) ** .5
    rows = read(out["files"]["fixture_points"])
    assert [(float(r["Ago vicino (mm)"]), r["Ago"]) for r in rows] == [(round(gap, 3), "100 mil")] * 2


@pytest.mark.xdist_group("fixture_flying")
def test_flying_points_get_no_nail_size(flying_board):
    board, _ = flying_board
    out = export(board, fixture={"pitch_mm": 40}, language="en")
    nails = {r["Access"]: (r["Nearest nail (mm)"], r["Nail"]) for r in read(out["files"]["fixture_points"])}
    assert nails == {"bed_of_nails": ("", "100 mil"), "flying_probe": ("", "")}


@pytest.mark.parametrize("gap,size", [(None, "100 mil"), (2.54, "100 mil"), (2.5, "75 mil"), (1.905, "75 mil"),
                                      (1.9, "50 mil"), (1.27, "50 mil"), (1.2, "")])
def test_nail_sizes(gap, size):
    from kicad_mcp.fixture_maps import nail
    assert nail(gap) == size
