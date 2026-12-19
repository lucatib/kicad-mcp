import asyncio
import zipfile
from pathlib import Path

import pytest
import shapely as geo

from kicad_mcp import server as s, layout_review as lr, fab


def test_snapshot_round_trip(tmp_path):
    p = tmp_path / "demo.kicad_sch"
    p.write_bytes(b"v1")
    key = s.create_checkpoint(str(p))["checkpoint"]
    p.write_bytes(b"v2")
    assert s.compare_checkpoints(str(p), key)["changed"]
    assert s.restore_checkpoint(str(p), key)["previous"]
    assert p.read_bytes() == b"v1"
    assert len(s.list_checkpoints(str(p))["checkpoints"]) == 2
    assert "error" in s.restore_checkpoint(str(p), "../file")
    (tmp_path / ".demo.kicad_sch.checkpoints" / key).write_bytes(b"oops")
    assert "error" in s.restore_checkpoint(str(p), key)
    assert p.read_bytes() == b"v1"


def test_preview():
    box = geo.box(4, 4, 6, 6)
    parts = {"U1": ((5, 5), box, True, [("VDD", (5, 5))]),
             "C1": ((5, 5), box, False, [("VDD", (5, 5)), ("GND", (6, 5))])}
    area = geo.box(0, 0, 20, 20).difference(geo.box(0, 0, 3, 3))
    proposal = lr.propose(parts, area, [], 1, .2)
    assert proposal["complete"] and proposal["before"]["collisions"]
    assert [r["reference"] for r in proposal["placements"]] == ["C1"]
    assert not lr.propose(parts, box, [], 1, .2)["complete"]
    assert lr.decoupling(parts, ["VDD"], "GND", 3)["flagged"] == 0


@pytest.mark.parametrize("target,function,expected", [
    ("stm32", "PA5", "GPIO_PIN_5"), ("zephyr", "PB4", "&gpiob 4"),
    ("arduino", "GPIO_3", "PIN_SDA 3"), ("esp32", "IO4", "PIN_SDA 4"),
    ("micropython", "GPIO7", "PIN_SDA = 7")])
def test_pinout(monkeypatch, target, function, expected):
    pins = [{"pin": "12", "net": "/SDA", "name": function}, {"pin": "2", "net": "GND", "name": "VSS"}]
    monkeypatch.setattr(s, "schematic_pin_map", lambda *args: {"pins": pins})
    result = s.generate_firmware_pinout("demo.kicad_sch", "U1", target)
    assert expected in result["content"]
    assert result["skipped"] == pins[1:] and result["bus_connections"] == pins[:1]


def test_catalog_and_quotes():
    names = {t["name"] for t in asyncio.run(s.search_tools("checkpoint", category="project"))["tools"]}
    assert "restore_checkpoint" in names
    quote = dict(approved=True, currency="EUR", stock=10, moq=5, part_number="abc",
                 price_breaks=[dict(qty=1, price=1)])
    line = dict(references=["R1"], currency="EUR", quantity=2, extended=8,
                offers=[quote, dict(quote, stock=4), dict(quote, currency="USD"), dict(quote, approved=False)])
    result = s.optimize_bom([line])
    assert result["potential_savings"] == {"EUR": 3}
    assert len(result["lines"][0]["ranked"]) == 1


@pytest.fixture
def board(tmp_path):
    src = Path(__file__).parent / "fixtures/drc_parity/proj.kicad_pcb"
    p = tmp_path / "demo.kicad_pcb"
    p.write_text(src.read_text().rstrip()[:-1] + """
    (net 1 "DP") (net 2 "DM") (net 3 "GND")
    (gr_rect (start 10 10)(end 50 40)(stroke(width 0.05)(type default))(fill no)(layer "Edge.Cuts"))
    (footprint "Test" (layer "F.Cu")(at 20 20)
        (property "Reference" "U1" (at 0 0)(layer "F.SilkS"))
        (pad "1" thru_hole circle (at 0 0)(size 2 2)(drill 1)(layers "*.Cu" "*.Mask")))
    (segment (start 15 15)(end 30 15)(width 0.2)(layer "F.Cu")(net 1))
    (segment (start 15 15.4)(end 30 15.4)(width 0.2)(layer "F.Cu")(net 2))
    (zone (net 3)(net_name "GND")(layer "B.Cu")(hatch edge 0.5)
      (connect_pads (clearance 0.2))(min_thickness 0.2)(fill yes (thermal_gap 0.3)(thermal_bridge_width 0.3))
      (polygon(pts(xy 11 11)(xy 25 11)(xy 25 35)(xy 11 35)))
      (filled_polygon(layer "B.Cu")(pts(xy 11 11)(xy 25 11)(xy 25 35)(xy 11 35))))
    )""")
    return str(p)


@pytest.mark.requires_kicad
def test_board(board):
    assert s.auto_place_components(board)["complete"]
    assert s.compare_placement(board, [])["after"]["collisions"] == []
    result = s.check_differential_pairs(board, "DP", "DM", .2)
    assert result["coupled_mm"]["DP"] == pytest.approx(15)
    assert s.analyze_return_paths(board, ["DP"], "B.Cu")["gaps"][0]["mm"] == pytest.approx(5)
    loads = [dict(reference="U1", watts=2, theta_ja=40, max_c=100)]
    assert s.analyze_thermal(board, loads)["hottest_first"][0]["margin_c"] == -5


@pytest.mark.requires_kicad
def test_cam(board, tmp_path):
    folder = tmp_path / "gerber"
    folder.mkdir()
    fab.gerbers_and_drill(s.install(), Path(board), folder)
    result = s.verify_manufacturing_package(board, str(folder))
    assert result["ok"], result
    assert result["linear_outline_mm"] == [40, 30]
    assert sum(d["round"] for d in result["drills"].values()) == 1
    archive = tmp_path / "bad.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for f in folder.iterdir():
            if f.suffix != ".gtl":
                z.writestr("fabrication/gerber/"+f.name, b"wrong" if f.suffix == ".drl" else f.read_bytes())
    result = s.verify_manufacturing_package(board, str(archive))
    assert not result["ok"] and result["missing"] and result["different"]


def test_sourcing_and_review(monkeypatch):
    monkeypatch.setattr(s.parts, "search", lambda *a, **k: {"parts": [{"part_number": "C1"}]})
    row = dict(references=["C1"], query="100nF", quantity=1, currency="USD")
    line = s.optimize_bom([row])["lines"][0]
    assert line["needs_review"] and not line["ranked"]
    for fn in ("run_drc", "run_erc", "validate_board_outline", "compare_placement", "check_decoupling"):
        monkeypatch.setattr(s, fn, lambda *a, **kw: {})
    monkeypatch.setattr(s, "check_dfm", lambda *a: {"error": "failed"})
    result = s.design_review("a.kicad_pcb", "a.kicad_sch", supplies=["VCC"])
    assert result["execution_errors"] == ["dfm"]
    assert "erc" in result["reports"] and "decoupling" in result["reports"]
