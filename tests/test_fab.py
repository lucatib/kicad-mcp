"""Manufacturing outputs on a real project: every exporter, and the fab package.

The package is what a board house reads, so its checks are about the files:
a zip with every Gerber and drill file, a BOM and CPL in the house's columns
that leave out DNP parts, and a DRC gate that stops a board with errors.
"""

from __future__ import annotations

import csv
import io
import json
import shutil
import zipfile

import pytest

from kicad_mcp import fab
from kicad_mcp.errors import ToolInputError

from project_fixture import demo, _demo_template  # noqa: F401 - fixtures

pytestmark = pytest.mark.requires_kicad


@pytest.fixture(scope="module")
def install():
    from kicad_mcp.discovery import find_install
    return find_install()


@pytest.fixture(scope="module")
def shared_demo(_demo_template, tmp_path_factory):
    """One copy of the demo for the tests that only read what the package wrote."""
    dest = tmp_path_factory.mktemp("fab-shared") / "demo"
    shutil.copytree(_demo_template, dest)
    return dest


@pytest.fixture(scope="module")
def package(install, shared_demo):
    """The full package, Italian, with JLCPCB's extras: built once, read by several tests.

    Every package export costs a DRC run and the whole Gerber set, so the
    read-only checks share this one instead of each exporting its own.
    """
    return fab.manufacturing_package(install, shared_demo / "demo.kicad_pcb", fab="jlcpcb",
                                     assembly_pdfs=False)


@pytest.mark.xdist_group("fab_package")
def test_default_package_layout(package, shared_demo):
    m = package
    assert "blocked" not in m and m["drc"]["ok"]
    names = set(zipfile.ZipFile(m["files"]["zip"]).namelist())
    assert m["files"]["zip"].endswith("demo_rev1_fabrication.zip")
    for want in ("fabrication/gerber/demo-F_Cu.gtl", "fabrication/gerber/demo-B_Cu.gbl",
                 "fabrication/gerber/demo-Edge_Cuts.gm1", "fabrication/gerber/demo-F_Mask.gts",
                 "fabrication/gerber/demo-F_Silkscreen.gto", "fabrication/gerber/demo-PTH.drl",
                 "fabrication/gerber/demo-PTH-drl_map.pdf", "fabrication/gerber/demo-drill-report.txt",
                 "fabrication/gerber/demo-job.gbrjob",
                 "fabrication/assembly/demo_bom.csv", "fabrication/assembly/demo_coordinate.csv"):
        assert want in names, want
    assert not any(n.endswith((".kicad_sch", ".zip")) for n in names)
    bom = list(csv.reader(open(m["files"]["bom"], encoding="utf-8")))
    assert bom[0] == ["Riferimenti", "Valore", "Footprint", "Qtà", "Descrizione", "MPN", "Note", "DNP"]
    r2 = next(row for row in bom if row[0] == "R2")
    assert r2[7] == "DNP"
    pos = list(csv.DictReader(open(m["files"]["positions"], encoding="utf-8")))
    assert {r["Ref"] for r in pos} == {"J1", "R1", "C1", "R2"}
    assert (shared_demo / "demo.pdf").is_file() and (shared_demo / "demo_bom.csv").is_file()
    facts = m["board_facts"]
    assert (facts["width_mm"], facts["height_mm"], facts["copper_layers"]) == (30.0, 20.0, 2)


@pytest.mark.xdist_group("fab_package")
def test_jlcpcb_extras(package):
    m = package
    bom = list(csv.reader(open(m["files"]["bom_jlcpcb"], encoding="utf-8")))
    assert bom[0] == ["Comment", "Designator", "Footprint", "LCSC Part #"]
    by_ref = {row[1]: row for row in bom[1:]}
    assert by_ref["R1"][3] == "C25804" and by_ref["C1"][3] == "C14663" and "R2" not in by_ref
    cpl = list(csv.DictReader(open(m["files"]["cpl_jlcpcb"], encoding="utf-8")))
    c1 = next(r for r in cpl if r["Designator"] == "C1")
    assert (c1["Mid X"], c1["Mid Y"], c1["Rotation"], c1["Layer"]) == ("22.0mm", "-10.0mm", "90.0", "Top")
    assert any("J1" in w for w in m["warnings"])  # no LCSC number


def test_english_names(install, demo):
    m = fab.manufacturing_package(install, demo / "demo.kicad_pcb", language="en", check_drc=False,
                                  assembly_pdfs=False, make_zip=False, schematic_pdf=False,
                                  interactive_bom=False)
    assert m["files"]["positions"].endswith("demo_positions.csv")


def test_rotation_offsets_by_footprint(install, shared_demo, tmp_path):
    parts = {p["reference"]: p for p in fab.design_parts(install, shared_demo / "demo.kicad_sch")}
    rows, _ = fab.cpl_rows(install, shared_demo / "demo.kicad_pcb", parts, "jlcpcb", {"R_0603*": 180})
    out = fab.write_cpl(rows, tmp_path / "cpl.csv", "jlcpcb")
    cpl = {r["Designator"]: r for r in csv.DictReader(open(out, encoding="utf-8"))}
    assert cpl["R1"]["Rotation"] == "180.0" and cpl["C1"]["Rotation"] == "90.0"


def test_drc_errors_block_and_can_be_accepted(install, demo):
    pcbnew = pytest.importorskip("pcbnew")
    path = demo / "demo.kicad_pcb"
    board = pcbnew.LoadBoard(str(path))
    j1 = next(f for f in board.GetFootprints() if f.GetReference() == "J1")
    r1 = next(f for f in board.GetFootprints() if f.GetReference() == "R1")
    r1.SetPosition(j1.GetPosition())  # courtyards overlap, pads short
    pcbnew.SaveBoard(str(path), board)
    m = fab.manufacturing_package(install, path, assembly_pdfs=False)
    assert m["blocked"] and m["drc"]["errors"]
    assert not (demo / "fabrication").exists()
    forced = fab.manufacturing_package(install, path, allow_drc_errors=True, assembly_pdfs=False,
                                       make_zip=False)
    assert "blocked" not in forced and forced["files"]["gerber"]


def test_accepting_a_violation_lets_it_through(install, demo):
    pcbnew = pytest.importorskip("pcbnew")
    path = demo / "demo.kicad_pcb"
    board = pcbnew.LoadBoard(str(path))
    r2 = next(f for f in board.GetFootprints() if f.GetReference() == "R2")
    r2.SetPosition(pcbnew.VECTOR2I(pcbnew.FromMM(29.9), pcbnew.FromMM(15)))  # over the edge
    pcbnew.SaveBoard(str(path), board)
    gate = fab.drc_gate(install, path)
    if gate["ok"]:
        pytest.skip("moving R2 over the edge made no DRC error on this KiCad")
    kinds = {e["type"] for e in gate["errors"]}
    for kind in kinds:
        fab.accept_violations(install, path, kind, "*R2*", note="test")
    again = fab.drc_gate(install, path)
    assert not [e for e in again["errors"] if any("R2" in i for i in e["items"])]
    assert again["accepted"]
    back = fab.accept_violations(install, path, item="*R2*", remove=True)
    assert back["removed"] >= 1


def test_pcbway_bom_reads_mount_type(install, shared_demo, tmp_path):
    lines, _ = fab.bom_lines(fab.design_parts(install, shared_demo / "demo.kicad_sch"), "pcbway")
    out = fab.write_bom(lines, tmp_path / "bom.csv", "pcbway", fab.mount_types(shared_demo / "demo.kicad_pcb"))
    rows = {r["Designator"]: r for r in csv.DictReader(open(out, encoding="utf-8"))}
    assert rows["J1"]["Type"] == "THT" and rows["R1"]["Type"] == "SMD"
    assert rows["R1"]["Description / Value"].startswith("10k")


@pytest.mark.slow
def test_assembly_pdfs(install, demo):
    from pdfminer.pdfpage import PDFPage
    from kicad_mcp import assembly_doc
    files = assembly_doc.make(install, demo / "demo.kicad_pcb", demo / "asm", render_quality="basic")
    for key, pages in (("placement_pdf", 2), ("views_pdf", 4)):
        data = open(files[key], "rb").read()
        assert data.startswith(b"%PDF")
        assert len(list(PDFPage.get_pages(io.BytesIO(data)))) == pages
    assert files["placement_pdf"].endswith("demo_piazzamento.pdf")
    assert files["views_pdf"].endswith("demo_top_bottom_2D_3D.pdf")


@pytest.mark.slow
def test_panel_with_kikit(install, demo):
    if fab.find_kikit() is None:
        pytest.skip("KiKit not installed")
    (demo / "kikit_panel.json").write_text(json.dumps({
        "layout": {"type": "grid", "rows": 2, "cols": 2, "hspace": "0mm", "vspace": "0mm"},
        "tabs": {"type": "full"}, "cuts": {"type": "vcuts"},
        "framing": {"type": "railslr", "width": "5mm", "space": "0mm"}}))
    m = fab.manufacturing_package(install, demo / "demo.kicad_pcb", assembly_pdfs=False)
    names = zipfile.ZipFile(m["files"]["zip"]).namelist()
    assert "fabrication/panel/gerber/demo_panel-User_Comments.gbr" in names
    assert "fabrication/panel/gerber/demo_panel-Edge_Cuts.gm1" in names
    assert m["panel"]["v_score_layer"] == "User.Comments"
    assert (demo / "panel" / "demo_panel.kicad_pcb").is_file()


@pytest.mark.slow
def test_every_exporter_writes_something(install, demo):
    board = demo / "demo.kicad_pcb"
    for fmt, kind in fab.PCB_EXPORTS.items():
        if fmt in ("u3d", "3dpdf", "brep", "xao", "ply", "stpz"):
            continue  # same OCC path as step; slow
        layers = ["F.Cu", "Edge.Cuts"] if fmt in fab.PLOTS else None
        r = fab.export_pcb(install, board, fmt, layers=layers)
        assert r["ok"], (fmt, r["stderr"])


def test_plot_to_one_file_or_a_folder(install, demo):
    board = demo / "demo.kicad_pcb"
    one = fab.export_pcb(install, board, "svg", demo / "x.svg", layers=["F.Cu", "Edge.Cuts"])
    assert one["ok"] and one["output_file"].endswith("x.svg")
    many = fab.export_pcb(install, board, "pdf", layers=["F.Cu", "Edge.Cuts"])
    assert many["ok"] and len(many["files"]) == 2


def test_unknown_option_is_refused_with_the_list(install, demo):
    with pytest.raises(ToolInputError) as err:
        fab.export_pcb(install, demo / "demo.kicad_pcb", "step", options={"bogus": True})
    assert "include-tracks" in err.value.remedy


def test_stats_are_numbers(install, demo):
    r = fab.export_pcb(install, demo / "demo.kicad_pcb", "stats")
    board = r["stats"]["board"]
    assert board["width"] == 30.0 and board["board_thickness"] == 1.6


def test_clean_stats_drops_int_max():
    assert fab.clean_stats({"a": "2147.4836 mm", "b": "0.2000 mm", "c": "12.5 mm²", "d": "x"}) == \
        {"a": None, "b": 0.2, "c": 12.5, "d": "x"}


def test_clean_stats_reads_a_decimal_comma():
    assert fab.clean_stats({"width": "30,0000 mm", "density": "6,78", "area": "600,00 mm²", "name": "a, 1,2"}) == \
        {"width": 30.0, "density": 6.78, "area": 600.0, "name": "a, 1,2"}


def test_bom_groups_and_skips():
    parts = [
        {"reference": "R1", "value": "10k", "footprint": "R:0603", "description": "", "fields": {"LCSC": "C1"},
         "dnp": False, "in_bom": True},
        {"reference": "R10", "value": "10k", "footprint": "R:0603", "description": "", "fields": {"LCSC": "C1"},
         "dnp": False, "in_bom": True},
        {"reference": "R2", "value": "10k", "footprint": "R:0603", "description": "", "fields": {"lcsc": "C1"},
         "dnp": False, "in_bom": True},
        {"reference": "TP1", "value": "TP", "footprint": "T:P", "description": "", "fields": {},
         "dnp": False, "in_bom": False},
        {"reference": "#PWR01", "value": "GND", "footprint": "", "description": "", "fields": {},
         "dnp": False, "in_bom": True},
    ]
    lines, left = fab.bom_lines(parts, "jlcpcb")
    assert len(lines) == 1 and lines[0]["references"] == ["R1", "R2", "R10"] and lines[0]["quantity"] == 3
    assert left == [{"reference": "TP1", "why": "excluded_from_bom"}]
