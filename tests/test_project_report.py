"""catalog_projects: one Markdown file with a section per KiCad project under a folder."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

import pytest

import test_explain
from kicad_mcp import circuit, cli, project_report, server
from kicad_mcp.errors import ToolInputError

BOARD = '(kicad_pcb\n\t(layers\n\t\t(0 "F.Cu" signal)\n\t\t(2 "B.Cu" signal)\n\t\t(5 "F.SilkS" user)\n\t)\n(footprint "R" (layer "F.Cu")))'


def _project(folder: Path, name: str, sch: bool = True, pcb: str | None = BOARD) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.kicad_pro").write_text("{}", encoding="utf-8")
    if sch:
        (folder / f"{name}.kicad_sch").write_text("(kicad_sch)", encoding="utf-8")
    if pcb is not None:
        (folder / f"{name}.kicad_pcb").write_text(pcb, encoding="utf-8")
    return folder / f"{name}.kicad_pro"


@pytest.fixture
def node(tmp_path_factory):
    xml = tmp_path_factory.mktemp("net") / "n.xml"
    xml.write_text(test_explain._xml(), encoding="utf-8")
    return circuit.Circuit.from_xml(xml)


@pytest.fixture
def rendered(monkeypatch, node):
    calls = []

    def render(install, board, output=None, **kwargs):
        calls.append((Path(board).stem, kwargs))
        if "broken" in Path(board).stem:
            return {"output_file": None, "stderr": "cannot load"}
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_bytes(b"png")
        return {"output_file": str(output)}

    monkeypatch.setattr(cli, "render_pcb", render)
    monkeypatch.setattr(project_report, "_schematic_picture", lambda *args: False)
    monkeypatch.setattr(circuit, "load", lambda install, path, variant=None: node)
    return calls


def _ics(values: dict[str, str], names=("N0", "N1", "N2", "N3")) -> dict[str, str]:
    """describe() on parts with four pins each, all on the same four nets, as {entry: value}."""
    nets = {n: circuit.Net(n, "", [circuit.Node(r, str(i), "", "") for r in values]) for i, n in enumerate(names)}
    parts = {r: circuit.Part(r, v, "", "", "", "", "/", {}) for r, v in values.items()}
    pins = {r: {str(i): n for i, n in enumerate(names)} for r in values}
    return _entries(circuit.Circuit("x", parts, nets, pins))


def _entries(c) -> dict[str, str]:
    return dict(e.removeprefix("**").split(":** ") for e in project_report.describe(c)[1].split(" · "))


def test_description_is_a_list_of_short_entries(node):
    e = _entries(node)
    assert e["Power supplies"] == "2"
    assert e["Microprocessor"] == "yes (STM32F103C8Tx)"
    assert e["Clock"] == "yes (8MHz)"
    assert e["Sensors"] == "yes (BME280)"
    assert (e["Memory"], e["Opto-isolated"], e["Motor driver"], e["Radio"]) == ("no",) * 4
    assert "CAN" in e["Buses"] and "I2C" in e["Buses"]
    assert e["Components"] == str(len(node.parts))
    assert len(project_report.describe(node)[1]) < 500


@pytest.mark.parametrize("value, entry, told", [
    ("ST72F324K", "Microprocessor", "yes (ST72F324K)"), ("LM7812", "Power supplies", "1"),
    ("24LC512", "Memory", "yes (24LC512)"), ("TLP181", "Opto-isolated", "yes (TLP181)"),
    ("EL3052", "Opto-isolated", "yes (EL3052)"), ("LM358", "Amplifiers", "1"),
    ("L6219DS", "Motor driver", "yes (L6219DS)"), ("HEADER 17X2", "Connectors", "1")])
def test_ics_without_a_description_are_known_by_their_value(value, entry, told):
    assert _ics({"U1": value})[entry] == told


def test_inputs_and_outputs_are_the_connector_nets_named_so():
    e = _ics({"CONN1": "8P", "REL1": "JRC-27F"}, ("IN1", "IN2", "REL1_NO", "VCC_IN_P", "REL_COM"))
    assert (e["Inputs"], e["Outputs"], e["Relays"], e["Connectors"]) == ("2", "1", "1", "1")


def test_a_connector_or_library_name_is_not_a_function():
    assert _ics({"X1": "MOTORE"})["Motor driver"] == "no"
    c = circuit.Circuit("x", {"U1": circuit.Part("U1", "XYZ", "", "SIGATOUCH32:XYZ", "", "", "/", {})}, {}, {})
    assert _entries(c)["Microprocessor"] == "no"


def test_unnamed_inputs_and_outputs_are_not_told_as_zero():
    e = _ics({"CONN1": "8P"})
    assert "Inputs" not in e and "Outputs" not in e
    assert e["Direction unknown"] == "4"


def test_connector_direction_uses_board_pin_types_once_per_net():
    types = {"a": "input", "b": "output", "c": "bidirectional", "d": "passive",
             "e": "power_in", "GND": "input", "+5V": "output", "RESET_IN": "passive"}
    nets = {n: circuit.Net(n, "", [circuit.Node("U1", "1", "", t),
                                  circuit.Node("J1", "1", "", "output")]) for n, t in types.items()}
    c = circuit.Circuit("x", {}, nets, {})
    assert project_report._connector_io(c, set(nets), {"J1"}) == {
        "Inputs": 2, "Outputs": 1, "Bidirectional": 1, "Direction unknown": 1}



def test_many_values_are_cut_short():
    assert _ics({f"U{i}": f"24LC0{i}" for i in range(1, 5)})["Memory"] == "yes (24LC01, 24LC02 +2)"


@pytest.mark.parametrize("values, purpose", [
    ({"U1": "PIC16F887", "U2": "SIM900B", "REL1": "5V"}, "GSM communication with relay outputs"),
    ({"U1": "L6219DS"}, "Motor control"), ({"V1": "EL84"}, "Valve amplifier"), ({"U1": "TDA7294"}, "Audio amplifier"),
    ({"U1": "LM7812"}, "Power supply"), ({"U1": "PIC16F887", "U2": "TLP181"}, "Microprocessor control with isolated I/O"),
    ({"CONN1": "8P"}, "Interconnection board"), ({"U1": "XYZ"}, "")])
def test_purpose_is_told_from_the_most_telling_parts(values, purpose):
    nets = {f"N{i}": circuit.Net(f"N{i}", "", [circuit.Node(r, str(i), "", "") for r in values]) for i in range(4)}
    parts = {r: circuit.Part(r, v, "", "", "", "", "/", {}) for r, v in values.items()}
    c = circuit.Circuit("x", parts, nets, {r: {str(i): f"N{i}" for i in range(4)} for r in values})
    assert project_report.describe(c)[0] == purpose


def test_explain_circuit_brief_gives_the_same_summary(node, rendered, monkeypatch):
    monkeypatch.setattr(server, "install", lambda: None)
    out = server.explain_circuit("board.kicad_sch", brief=True)
    assert out["function"] == "Microprocessor control with CAN"
    assert out["entries"]["Power supplies"] == 2 and out["entries"]["Sensors"] == "yes (BME280)"
    assert "blocks" not in out and "explanation" not in out


def test_markdown_characters_in_names_are_escaped():
    assert project_report._escape("A_B *x* ~{RST}\n<b>") == r"A\_B \*x\* \~{RST} \<b\>"


def test_every_project_gets_a_section(tmp_path, rendered):
    _project(tmp_path / "a b", "one")
    _project(tmp_path / "two", "two")
    _project(tmp_path / "two" / "two-backups", "old")
    _project(tmp_path / ".history", "hidden")
    out = project_report.report(None, str(tmp_path))

    text = (tmp_path / "REPORT.md").read_text(encoding="utf-8")
    assert (out["projects"], out["added"], out["remaining"]) == (2, 2, 0)
    assert text.count("\n## ") == 2
    assert "\n## one — Microprocessor control with CAN\n" in text
    assert "[Open in KiCad](a%20b/one.kicad_pro)" in text
    assert "[Open in KiCad](two/two.kicad_pro)" in text
    assert text.count("**Layers:** 2") == 2
    assert len(list((tmp_path / "report_images").glob("*.png"))) == text.count("![") == 2
    assert all(kw["rotate"] == "-45,0,45" for _, kw in rendered)


def test_projects_of_one_name_keep_their_own_picture(tmp_path, rendered):
    _project(tmp_path / "a", "main")
    _project(tmp_path / "b", "main")
    project_report.report(None, str(tmp_path))
    assert len(list((tmp_path / "report_images").glob("main-*.png"))) == 2


def test_a_second_run_redoes_only_what_changed_and_keeps_other_text(tmp_path, rendered):
    _project(tmp_path / "a", "a")
    pro = _project(tmp_path / "b", "b")
    report = tmp_path / "REPORT.md"
    report.write_text("# Mine\n\nMy notes.\n", encoding="utf-8")
    project_report.report(None, str(tmp_path))
    first = report.read_text(encoding="utf-8")
    assert first.startswith("# Mine\n\nMy notes.\n")
    rendered.clear()

    out = project_report.report(None, str(tmp_path))
    assert (out["up_to_date"], rendered) == (2, [])
    assert report.read_text(encoding="utf-8") == first

    os.utime(pro.with_suffix(".kicad_pcb"), (1, 1))
    _project(tmp_path / "c", "c")
    out = project_report.report(None, str(tmp_path))
    assert (out["added"], out["updated"], out["up_to_date"]) == (1, 1, 1)
    assert sorted(n for n, _ in rendered) == ["b", "c"]
    text = report.read_text(encoding="utf-8")
    assert text.count("\n## ") == 3 and "My notes." in text

    rendered.clear()
    assert project_report.report(None, str(tmp_path), refresh=True)["updated"] == 3


def test_a_deleted_project_loses_its_section(tmp_path, rendered):
    _project(tmp_path / "a", "a")
    _project(tmp_path / "b", "b")
    project_report.report(None, str(tmp_path))
    shutil.rmtree(tmp_path / "b")
    assert project_report.report(None, str(tmp_path))["removed"] == ["b/b.kicad_pro"]
    assert "## b" not in (tmp_path / "REPORT.md").read_text(encoding="utf-8")


def test_two_folders_can_share_a_report(tmp_path, rendered):
    _project(tmp_path / "a", "a")
    _project(tmp_path / "b", "b")
    out = tmp_path / "all.md"
    project_report.report(None, str(tmp_path / "a"), str(out))
    second = project_report.report(None, str(tmp_path / "b" / "b.kicad_pro"), str(out))
    assert "removed" not in second
    assert out.read_text(encoding="utf-8").count("\n## ") == 2


def test_limit_leaves_the_rest_for_the_next_call(tmp_path, rendered):
    for n in "abc":
        _project(tmp_path / n, n)
    assert project_report.report(None, str(tmp_path), limit=2)["remaining"] == 1
    out = project_report.report(None, str(tmp_path), limit=2)
    assert (out["added"], out["up_to_date"], out["remaining"]) == (1, 2, 0)


def test_panel_and_production(tmp_path, rendered):
    plain = _project(tmp_path / "plain", "plain")
    made = _project(tmp_path / "made", "made")
    _project(tmp_path / "made" / "panel", "made_panel", sch=False)
    assert project_report.report(None, str(tmp_path))["projects"] == 2  # the panel is not a project
    text = (tmp_path / "REPORT.md").read_text(encoding="utf-8")
    assert "**Panel:** yes · **In production:** ?" in text
    assert "**Panel:** no · **In production:** ?" in text

    plain.write_text('{"text_variables": {"Production": "yes", "PANEL": "no"}}', encoding="utf-8")
    out = project_report.report(None, str(tmp_path))
    assert (out["updated"], out["up_to_date"]) == (1, 1)
    assert "**Panel:** no · **In production:** yes" in (tmp_path / "REPORT.md").read_text(encoding="utf-8")
    assert made


def test_missing_parts_of_a_project_are_said(tmp_path, rendered):
    _project(tmp_path / "noboard", "noboard", pcb=None)
    _project(tmp_path / "empty", "empty", pcb='(kicad_pcb (layers (44 "Edge.Cuts" user)))')
    _project(tmp_path / "nosch", "nosch", sch=False)
    assert "problems" not in project_report.report(None, str(tmp_path))
    text = (tmp_path / "REPORT.md").read_text(encoding="utf-8")
    assert "*No board file.*" in text and "*The board is empty.*" in text and "No schematic file. · **Layers:** 2" in text
    assert "**Layers:** no board" in text


def test_without_a_board_the_schematic_is_shown(tmp_path, rendered, monkeypatch):
    def draw(install, sch, image):
        image.parent.mkdir(parents=True, exist_ok=True)
        image.write_bytes(b"png")
        return True

    monkeypatch.setattr(project_report, "_schematic_picture", draw)
    _project(tmp_path / "noboard", "noboard", pcb=None)
    _project(tmp_path / "board", "board")
    pdf = _project(tmp_path / "pdf", "pdf", pcb=None).parent
    (pdf / "pdf_sources.json").write_text("{}", encoding="utf-8")
    (pdf / "source.pdf").write_bytes(b"")
    project_report.report(None, str(tmp_path))
    text = (tmp_path / "REPORT.md").read_text(encoding="utf-8")
    assert text.count('schematic" width="480">](report_images/') == 2 and "*No board file.*" in text
    assert "[Original PDF](pdf/source.pdf)" in text
    assert project_report.report(None, str(tmp_path))["up_to_date"] == 3
    next((tmp_path / "report_images").glob("noboard-*.png")).unlink()
    assert project_report.report(None, str(tmp_path))["updated"] == 1


def test_the_schematic_page_with_the_most_on_it_is_drawn(tmp_path, monkeypatch):
    pdfium = pytest.importorskip("pypdfium2")
    Image = pytest.importorskip("PIL.Image")

    def export(install, args):
        doc = pdfium.PdfDocument.new()
        for spots in (1, 3, 0):                                # squares on each page, the second page's wide apart
            page = doc.new_page(600, 400)
            for k in range(spots):
                square = pdfium.raw.FPDFPageObj_CreateNewRect(100 + 150 * k, 100, 20, 20)
                pdfium.raw.FPDFPath_SetDrawMode(square, pdfium.raw.FPDF_FILLMODE_ALTERNATE, False)
                pdfium.raw.FPDFPage_InsertObject(page, square)
            page.gen_content()
        doc.save(args[args.index("-o") + 1])
        return {}

    monkeypatch.setattr(cli, "run_cli", export)
    image = tmp_path / "images" / "s.png"
    assert project_report._schematic_picture(None, tmp_path / "s.kicad_sch", image)
    with Image.open(image) as picture:
        assert picture.width == pytest.approx(1600, abs=3) and picture.width > 8 * picture.height


def test_a_failure_is_reported_and_tried_again(tmp_path, rendered):
    _project(tmp_path / "broken", "broken")
    _project(tmp_path / "ok", "ok")
    for _ in range(2):
        rendered.clear()
        out = project_report.report(None, str(tmp_path))
        assert out["problems"] == {"broken/broken.kicad_pro": {"image": "cannot load"}}
        assert "broken" in [n for n, _ in rendered]


def test_wrong_arguments(tmp_path, rendered):
    for args in ((str(tmp_path / "nope"),), (str(tmp_path),)):
        with pytest.raises(ToolInputError):
            project_report.report(None, *args)
    _project(tmp_path, "a")
    with pytest.raises(ToolInputError):
        project_report.report(None, str(tmp_path), str(tmp_path / "a.txt"))


@pytest.mark.requires_kicad
def test_tool_on_a_real_project(tmp_path):
    src = Path(__file__).parent / "fixtures" / "amplikt88"
    shutil.copytree(src, tmp_path / "amp")
    if not list((tmp_path / "amp").glob("*.kicad_pro")):
        (tmp_path / "amp" / "amplikt88.kicad_pro").write_text("{}", encoding="utf-8")
    out = server.catalog_projects(str(tmp_path))
    assert out["added"] == 1 and "problems" not in out
    assert "**Power supplies:**" in Path(out["report"]).read_text(encoding="utf-8")


def test_preview_only_omits_wholly_external_pads():
    corners = ["0 0", "10 0", "10 10", "0 10"]
    board = "".join(f'\t(gr_line (start {a}) (end {b}) (layer "Edge.Cuts")\n\t)\n'
                    for a, b in zip(corners, corners[1:] + corners[:1]))
    for ref, angle in [("R1", 0), ("R2", 90)]:
        board += (f'\t(footprint "R"\n\t\t(at 5 12 {angle})\n\t\t(property "Reference" "{ref}")\n'
                  '\t\t(pad "1" smd rect (at 3 0))\n\t)\n')
    preview, outside = project_report._preview_board(board)
    assert outside == ["R1"] and "R1" not in preview and "R2" in preview
    assert project_report._preview_board(BOARD) == (BOARD, [])
