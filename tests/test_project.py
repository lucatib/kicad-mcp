"""New projects, hierarchical sheets and annotation -- connectivity checked by kicad-cli's netlist."""

from __future__ import annotations

import json

import pytest

from kicad_mcp import cli as kcli
from kicad_mcp import project
from kicad_mcp.errors import ToolInputError

pytestmark = pytest.mark.requires_kicad


@pytest.fixture(scope="module")
def install():
    from kicad_mcp.discovery import find_install
    return find_install()


def test_templates_are_listed(install):
    names = {t["name"] for t in project.list_templates(install)}
    assert "RaspberryPi-HAT" in names and "Arduino_Uno" in names


def test_blank_project_with_outline(install, tmp_path):
    pytest.importorskip("pcbnew")
    out = project.create_project(install, tmp_path, "demo", title="Demo", company="PV", revision="B",
                                 copper_layers=4, board_size={"width": 50, "height": 30})
    assert out["opens_in_kicad"]
    import pcbnew
    pcb = pcbnew.LoadBoard(out["board"])
    assert pcb.GetCopperLayerCount() == 4
    assert pcb.GetTitleBlock().GetRevision() == "B"
    assert round(pcbnew.ToMM(pcb.GetBoardEdgesBoundingBox().GetWidth())) == 50
    assert json.loads((tmp_path / "demo.kicad_pro").read_text())["meta"]["filename"] == "demo.kicad_pro"
    assert '(rev "B")' in (tmp_path / "demo.kicad_sch").read_text()


def test_project_from_a_template_is_renamed(install, tmp_path):
    out = project.create_project(install, tmp_path, "myhat", template="RaspberryPi-HAT")
    assert out["board"].endswith("myhat.kicad_pcb")
    assert not list(tmp_path.glob("RaspberryPi-HAT.*"))
    assert '(project "RaspberryPi-HAT"' not in (tmp_path / "myhat.kicad_sch").read_text()


def test_existing_project_is_not_overwritten(install, tmp_path):
    project.create_project(install, tmp_path, "a")
    with pytest.raises(ToolInputError):
        project.create_project(install, tmp_path, "a")


def test_sheet_joins_nets_and_annotation_spans_sheets(install, tmp_path):
    from kicad_mcp.editor import SchematicEditor
    from kicad_mcp.symbols import SymbolIndex
    project.create_project(install, tmp_path, "h")
    root = tmp_path / "h.kicad_sch"
    sheet = project.add_sheet(install, root, "Power", x=80, pins=[
        {"name": "VIN", "direction": "input"}, {"name": "5V", "direction": "output", "net": "P5V"}])
    assert sheet["created_file"] and sheet["page"] == "2"
    index = SymbolIndex(install, tmp_path)
    for f, pins in ((root, {"1": "VIN", "2": "P5V"}), (sheet["file"], {"1": "VIN", "2": "5V"})):
        e = SchematicEditor.load(f)
        e.place_symbol(index, "Device:R", pins, reference="R?", value="1k")
        e.save()
    ann = project.annotate(root)
    assert sorted(c["to"] for c in ann["changes"]) == ["R1", "R2"]
    net = kcli.parse_kicadxml_netlist(kcli.export_netlist(install, root, tmp_path / "n.xml")["output_file"])
    nets = {n["name"]: sorted(f"{x['reference']}.{x['pin']}" for x in n["nodes"]) for n in net["nets"]}
    assert nets["/VIN"] == ["R1.1", "R2.1"] and nets["/P5V"] == ["R1.2", "R2.2"]


def test_annotate_reset_and_dry_run(install, tmp_path):
    from kicad_mcp.editor import SchematicEditor
    from kicad_mcp.symbols import SymbolIndex
    project.create_project(install, tmp_path, "r")
    root = tmp_path / "r.kicad_sch"
    index = SymbolIndex(install, tmp_path)
    for ref in ("R5", "R9"):
        e = SchematicEditor.load(root)
        e.place_symbol(index, "Device:R", {"1": "A", "2": "B"}, reference=ref, value="1k")
        e.save()
    before = root.read_text()
    dry = project.annotate(root, reset=True, dry_run=True)
    assert sorted(c["to"] for c in dry["changes"]) == ["R1", "R2"] and root.read_text() == before
    project.annotate(root, reset=True)
    assert '"R1"' in root.read_text() and '"R9"' not in root.read_text()


def test_annotate_writes_nothing_if_a_sheet_changed_meanwhile(install, tmp_path, monkeypatch):
    from kicad_mcp.editor import SchematicEditor
    from kicad_mcp.schematic import StaleSchematicError
    from kicad_mcp.symbols import SymbolIndex
    project.create_project(install, tmp_path, "s")
    root = tmp_path / "s.kicad_sch"
    index = SymbolIndex(install, tmp_path)
    e = SchematicEditor.load(root)
    e.place_symbol(index, "Device:R", {"1": "A", "2": "B"}, reference="R7", value="1k")
    e.save()
    real = project.current_digest
    calls = {"n": 0}

    def saved_in_kicad_after_reading(path):
        calls["n"] += 1
        return real(path) if calls["n"] == 1 else "changed"

    monkeypatch.setattr(project, "current_digest", saved_in_kicad_after_reading)
    before = root.read_text()
    with pytest.raises(StaleSchematicError):
        project.annotate(root, reset=True)
    assert root.read_text() == before


@pytest.mark.parametrize("template", ["..", "../template/RaspberryPi-HAT", "PATH"])
def test_a_template_is_never_a_path_elsewhere(install, tmp_path, template):
    """An absolute path or .. would copy a project folder from anywhere on disk, past --root."""
    elsewhere = tmp_path / "secret"
    elsewhere.mkdir()
    (elsewhere / "x.kicad_pro").write_text("{}")
    out = tmp_path / "out"
    with pytest.raises(ToolInputError):
        project.create_project(install, out, "p", template=str(elsewhere) if template == "PATH" else template)
    assert not (out / "x.kicad_pro").exists()
