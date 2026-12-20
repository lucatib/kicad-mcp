"""Pages read from a PDF or a picture added to an existing project as new sheets (pdf/project.add_pages)."""

from pathlib import Path

import pytest

from kicad_mcp import project as kproject
from kicad_mcp import sexpr
from kicad_mcp.altium.verify import schematic_pin_nets
from kicad_mcp.errors import ToolInputError
from kicad_mcp.pdf import project as pdfproject
from kicad_mcp.pdf import reader, recognise

from test_pdf_import import install, regulator  # noqa: F401 - fixture

pytestmark = pytest.mark.slow  # kicad-cli runs


def _page(tmp_path):
    pdf = tmp_path / "regulator.pdf"
    pdf.write_bytes(regulator().pdf())
    return pdf, recognise.recognise(reader.read(pdf)[0])


@pytest.fixture
def base(install, tmp_path):
    """A one-sheet project (R1, C1, U1, GND) made by the importer itself."""
    pdf, c = _page(tmp_path)
    out = tmp_path / "base"
    pdfproject.write_project(install, [c], source=pdf, out=out, name="base", net_scope="global",
                             overwrite=False, skipped=[])
    return out / "base.kicad_sch"


def _add(install, tmp_path, root, **kw):
    pdf, c = _page(tmp_path)
    return pdfproject.add_pages(install, [c], source=pdf, root=root, net_scope="global", skipped=[], **kw)


def _sheets(root: Path) -> list[str]:
    tree = sexpr.parse(root.read_text(encoding="utf-8"))
    return [str(p[2]) for s in sexpr.children(tree, "sheet") for p in sexpr.children(s, "property")
            if p[1] == "Sheetfile"]


def test_a_page_becomes_a_sheet(install, base, tmp_path):
    r = _add(install, tmp_path, base)
    assert r["mode_used"] == "add"
    assert _sheets(base) == ["regulator.kicad_sch"]
    assert (base.parent / "regulator.kicad_sch").is_file()
    assert r["sheets"] == [{"name": "regulator", "file": str(base.parent / "regulator.kicad_sch"), "page": "2"}]
    assert r["aligned"], r["netlist_check"]
    assert (base.parent / "base_imported.kicad_sym").is_file()
    assert "base_imported" in (base.parent / "sym-lib-table").read_text(encoding="utf-8")


def test_clashing_designators_renamed(install, base, tmp_path):
    r = _add(install, tmp_path, base)
    given = {d["was"]: d for d in r["to_review"]["designators_given"]}
    assert given["R1"]["now"] == "R901" and given["R1"]["why"] == "already in the project"
    nets = schematic_pin_nets(install, base)
    refs = {ref for pins in nets.values() for ref, _ in pins if not ref.startswith("#")}
    assert {"R1", "C1", "U1", "R901", "C901", "U901"} <= refs


def test_supply_joins_project_net(install, base, tmp_path):
    _add(install, tmp_path, base)
    nets = schematic_pin_nets(install, base)
    joined = [pins for pins in nets.values() if {r for r, _ in pins} >= {"C1", "C901"}]
    assert joined, "the added page's GND is not the project's GND"


def test_power_references_continue(install, base, tmp_path):
    _add(install, tmp_path, base)
    text = (base.parent / "regulator.kicad_sch").read_text(encoding="utf-8")
    assert '"#PWR0001"' not in text


def test_adding_twice_keeps_both(install, base, tmp_path):
    first = _add(install, tmp_path, base)
    second = _add(install, tmp_path, base)
    assert _sheets(base) == ["regulator.kicad_sch", "regulator_2.kicad_sch"]
    assert second["sheets"][0]["name"] == "regulator 2" and second["sheets"][0]["page"] == "3"
    assert second["aligned"], second["netlist_check"]
    assert {d["now"] for d in second["to_review"]["designators_given"]} >= {"R902"}
    assert first["sheets"][0]["file"] != second["sheets"][0]["file"]


def test_stale_root_writes_nothing(install, base, tmp_path, monkeypatch):
    folder = base.parent
    before = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    real = kproject.add_sheet

    def saved_in_kicad_meanwhile(*a, **kw):
        base.write_text(base.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        return real(*a, **kw)

    monkeypatch.setattr(kproject, "add_sheet", saved_in_kicad_meanwhile)
    with pytest.raises(ToolInputError, match="changed on disk"):
        _add(install, tmp_path, base)
    after = {p.name: p.read_bytes() for p in folder.iterdir() if p.is_file()}
    assert set(after) == set(before)
    assert {k: v for k, v in after.items() if k != base.name} == {k: v for k, v in before.items() if k != base.name}


# --- the three tools ----------------------------------------------------------------------

def test_import_pdf_add_mode(install, base, tmp_path):
    from kicad_mcp.pdf import importer
    pdf, _ = _page(tmp_path)
    r = importer.convert(install, pdf, mode="add", project=str(base.parent))
    assert (r["mode_used"], r["target_reason"]) == ("add", "asked")
    assert _sheets(base) == ["regulator.kicad_sch"] and r["aligned"]


def test_import_image_add_mode(install, base, tmp_path):
    from PIL import Image

    from kicad_mcp.image import importer
    from test_image_import import READING
    png = tmp_path / "photo.png"
    Image.new("L", (800, 600), 255).save(png)
    r = importer.convert_image(install, png, circuit=READING, mode="add", project=str(base.with_suffix(".kicad_pro")))
    assert r["mode_used"] == "add" and r["reading"] == "ai" and r["aligned"]
    assert _sheets(base) == ["photo.kicad_sch"]


def test_import_pdf_image_add_mode(install, base, tmp_path):
    from PIL import Image

    from kicad_mcp.image import importer
    from test_image_import import READING

    scan = tmp_path / "scan.pdf"
    Image.new("RGB", (800, 600), "white").save(scan, resolution=300)
    report = importer.convert_pdf_image(install, scan, circuit=READING, mode="add", project=str(base))
    assert (report["mode_used"], report["target_reason"]) == ("add", "asked")
    assert report["aligned"] and _sheets(base) == ["scan.kicad_sch"]


def test_auto_without_open_project_makes_new(install, base, tmp_path):
    from kicad_mcp.pdf import importer
    pdf, _ = _page(tmp_path)
    r = importer.convert(install, pdf)
    assert r["mode_used"] == "new" and r["target_reason"] == "KiCad is not running"
    assert _sheets(base) == []


def test_auto_adds_to_the_open_project(install, base, tmp_path, monkeypatch):
    from kicad_mcp.pdf import importer, target
    monkeypatch.setattr(target, "_live_board", lambda: base.with_suffix(".kicad_pcb"))
    pdf, _ = _page(tmp_path)
    r = importer.convert(install, pdf)
    assert r["mode_used"] == "add" and r["target_reason"].startswith("one page and base open")
    assert _sheets(base) == ["regulator.kicad_sch"]
    assert "Revert" in r["kicad_reload"]["message"]


def test_bad_mode_is_refused_before_reading(tmp_path):
    from kicad_mcp.pdf import importer
    pdf, _ = _page(tmp_path)
    with pytest.raises(ToolInputError, match="mode"):
        importer.convert(None, pdf, mode="merge")
