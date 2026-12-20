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


@pytest.mark.requires_kicad
def test_advanced_board(board):
    before = Path(board).read_bytes()
    result = s.auto_design_optimize(board, iterations=2, place=False)
    assert "history" in result, result
    assert len(result["history"]) == 2 and not result["applied"]
    assert not any("failure" in row for row in result["history"]), result
    assert Path(board).read_bytes() == before
    assert s.check_creepage_clearance(board, "DP", "DM", .25, .3)["review_required"]
    assert s.thermal_map(board, {"U1": .1})["peak_c"] > 25
    assert s.check_emi_emc(board, ["DP"], "B.Cu")["return_paths"]["gaps"]
    pair = s.route_differential_pair(board, "DP", "DM", .2, .2, centerline=[[18, 30], [30, 30]])
    assert len(pair.get("tracks", [])) == 2, pair
    assert Path(board).read_bytes() == before


@pytest.mark.requires_kicad
def test_spec_and_erc(tmp_path):
    specs = [dict(lib_id="Device:R", value="1k", reference="R1", assignments={"1": "IN"},
                  footprint="Resistor_SMD:R_0603_1608Metric")]
    out = s.design_from_requirements(str(tmp_path), "demo", specs, 50, 40)
    assert "sync" in out, out
    sch = out["schematic"]
    before = Path(sch).read_bytes()
    result = s.auto_fix_erc(sch, {"R1": ["2"]})
    assert result.get("improved"), result
    assert Path(sch).read_bytes() == before
    assert s.auto_fix_erc(sch, {"R1": ["2"]}, True)["applied"]
    assert "R1" in s.generate_documentation(sch)["markdown"]
    assert s.auto_layout_schematic(sch)["moves"]



@pytest.mark.requires_kicad
def test_two_faces_and_panel(board, tmp_path):
    result = s.auto_place_components(board, rotate=True, both_sides=True)
    assert result.get("complete"), result
    assert "angle" in result["placements"][0]
    folder = tmp_path / "panel"
    folder.mkdir()
    fab.gerbers_and_drill(s.install(), Path(board), folder, extra_layers=("User.Comments", "Cmts.User"))
    archive = tmp_path / "panel.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for f in folder.iterdir():
            z.write(f, "fabrication/panel/gerber/"+f.name)
            z.writestr("fabrication/gerber/"+f.name, b"wrong")
    assert s.verify_panel_package(board, str(archive))["ok"]


def test_project_snapshot(tmp_path):
    part = tmp_path / "local.pretty" / "demo.kicad_mod"
    part.parent.mkdir()
    part.write_bytes(b"old")
    key = s.project_checkpoint(str(tmp_path))["checkpoint"]
    part.write_bytes(b"new")
    assert s.project_checkpoint(str(tmp_path), restore=key)["previous"] != key
    assert part.read_bytes() == b"old"
    assert key in s.project_checkpoint(str(tmp_path), listing=True)["checkpoints"]


def test_limits():
    assert s.calculate_component_values("divider", dict(vin=6, vout=3, r_bottom=10))["r_top_ohm"] == 10
    assert s.calculate_component_values("filter", dict(hz=100, c_f=1e-6))["r_ohm"] == pytest.approx(1591.55, rel=.001)
    assert not s.power_budget([dict(net="A", voltage_v=3, capacity_a=1, loads_a={"U1": .9})])["rails"][0]["ok"]
    row = dict(net="A", voh_min=3, vih_min=2, vol_max=.4, vil_max=.8, drive_max=5,
               abs_max=3.6, drive_min=0, abs_min=-.2)
    assert not s.check_voltage_compatibility([row])["links"][0]["ok"]


def test_step(tmp_path):
    pytest.importorskip("OCP")
    from OCP.STEPControl import STEPControl_Writer, STEPControl_AsIs
    from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
    from kicad_mcp import mechanical
    writer = STEPControl_Writer()
    writer.Transfer(BRepPrimAPI_MakeBox(2, 2, 2).Shape(), STEPControl_AsIs)
    path = str(tmp_path / "test.step")
    writer.Write(path)
    assert "bounds_mm" in s.import_step_enclosure(path)
    objects = {"A": mechanical.read(path), "B": mechanical.read(path, (1, 0, 0)),
               "C": mechanical.read(path, (5, 0, 0))}
    assert mechanical.collisions(objects)[0]["volume_mm3"] == pytest.approx(4)


def _score(**changes):
    from kicad_mcp.optimizer import HARD
    row = dict.fromkeys(HARD, 0)
    row.update(length_mm=10, vias=3, hpwl_mm=5, via_cost=0, warnings=0, types={}, error_types={}, open_nets={})
    return row | changes


@pytest.mark.parametrize("new, old", [
    (dict(vias=2), {}),
    (dict(warnings=1, types={"silk_overlap": 1}), dict(warnings=2, types={"silk_overlap": 2})),
    # Connections closed and overlaps gone are worth a few silkscreen warnings.
    (dict(warnings=5, types={"silk_overlap": 5}), dict(open_connections=5, open_nets={"A": 5}, conflicts=6)),
    (dict(warnings=2, types={"silk_overlap": 2}), dict(errors=1, types={"clearance": 1}, error_types={"clearance": 1})),
])
def test_optimizer_takes(new, old):
    from kicad_mcp.optimizer import rejection
    assert rejection(_score(**new), _score(**old)) is None


@pytest.mark.parametrize("new, old, why", [
    (dict(vias=0, errors=1), {}, "errors"),
    (dict(length_mm=1, warnings=1, types={"silk_overlap": 1}), {}, "silk_overlap"),
    (dict(length_mm=20), {}, "shorter"),
    # Fewer opens never pay for an error, nor one kind of error or open net for another.
    (dict(errors=1), dict(open_connections=9, open_nets={"A": 9}), "errors"),
    (dict(open_connections=1, open_nets={"A": 1}), dict(errors=9), "open_connections"),
    (dict(errors=1, types={"shorting_items": 1}, error_types={"shorting_items": 1}),
     dict(errors=3, types={"clearance": 3}, error_types={"clearance": 3}), "shorting_items"),
    (dict(open_connections=1, open_nets={"B": 1}), dict(open_connections=3, open_nets={"A": 3}), "B"),
])
def test_optimizer_refuses_and_says_why(new, old, why):
    from kicad_mcp.optimizer import rejection
    assert why in rejection(_score(**new), _score(**old))


@pytest.mark.requires_kicad
@pytest.mark.parametrize("demo", ["ecc83/ecc83-pp", "pic_programmer/pic_programmer", "stickhub/StickHub"])
def test_demo_review(demo, tmp_path):
    import os
    import shutil
    root = os.environ.get("KICAD_MCP_KICAD_ROOT")
    if not root:
        pytest.skip("Set KICAD_MCP_KICAD_ROOT to run demo checks")
    src = Path(root) / "share/kicad/demos" / (demo+".kicad_pcb")
    if not src.is_file():
        pytest.skip("Demo unavailable")
    path = tmp_path / src.name
    shutil.copyfile(src, path)
    result = s.compare_placement(str(path), [])
    assert result.get("before", {}).get("hpwl_mm", 0) > 0, result
    assert path.read_bytes() == src.read_bytes()


@pytest.mark.requires_kicad
def test_copper_proposals(board):
    from kicad_mcp import pcb_engineering as pe
    p = Path(board)
    text = p.read_text()
    zone = text[text.index("(zone "):text.rindex(")")]
    p.write_text(text[:text.rindex(")")] + zone.replace("B.Cu", "F.Cu") + ")")
    result = s.via_stitching(board, pitch_mm=4)
    assert result.get("count", 0) > 0, result
    result = s.via_fencing(board, [[13, 19], [13, 30]], pitch_mm=2)
    assert result.get("count", 0) > 0, result
    assert pe.ground(p, "GND", ["F.Cu", "B.Cu"], None)["existing"]


def test_circuit_heuristics(monkeypatch):
    netlist = dict(components=[dict(reference="U1", value="STM32", footprint="QFP")],
                   nets=[dict(name="/SDA", nodes=[dict(reference="U1", pin="1")])])
    monkeypatch.setattr(s, "_read_schematic_netlist", lambda *args: netlist)
    assert s.identify_circuit_blocks("x")["blocks"][0]["kind"] == "microcontroller"
    assert s.validate_circuit("x", {"U1.1": "GND"})["issues"]
    assert s.check_missing_components("x")["suspected"]
    assert s.explain_circuit("x")["interfaces"] == ["/SDA"]
    assert s.suggest_improvements("x")["suggestions"]
    monkeypatch.setattr(s.parts, "search", lambda *a, **k: {"parts": [dict(package="QFP", voltage=3)]})
    assert s.find_equivalent_parts("x", "QFP", {"voltage": 3})["candidates"]



@pytest.mark.requires_kicad
def test_points_and_routing(board):
    before = Path(board).read_bytes()
    result = s.generate_test_points(board, nets=["DP"])
    assert "sites" in result, result
    assert result["sites"][0]["net"] == "DP"
    result = s.auto_fix_drc(board, iterations=2)
    assert "best" in result and not result["applied"], result
    assert Path(board).read_bytes() == before


@pytest.mark.requires_kicad
def test_via_arc_lengths(board):
    p = Path(board)
    p.write_text(p.read_text().rstrip()[:-1]+"""
    (via (at 30 15) (size 0.6) (drill 0.3) (layers "F.Cu" "B.Cu") (net 1))
    (arc (start 30 15)(mid 31 16)(end 30 17)(width 0.2)(layer "B.Cu")(net 1))
    )""")
    result = s.check_differential_pairs(board, "DP", "DM", .2)
    assert result["via_mm"]["DP"] == pytest.approx(1.6)
    assert result["skew_mm"] == pytest.approx(1.6+3.14159, abs=.001)



@pytest.mark.requires_kicad
@pytest.mark.parametrize("flaw", ["none", "silkscreen"])
def test_auto_fix_drc_leaves_alone_what_rerouting_cannot_mend(board, monkeypatch, flaw):
    from kicad_mcp import board_edit
    path = Path(board)
    text = path.read_text().split('(footprint "Test"')[0]  # outline only: nothing to route, no violation
    if flaw == "silkscreen":
        text += '(gr_text "OVER THE EDGE" (at 50 25 0) (layer "F.SilkS") (effects (font (size 1 1) (thickness 0.15))))'
    path.write_text(text + ")")
    monkeypatch.setattr(board_edit, "route", lambda *a, **k: pytest.fail("nothing here needs rerouting"))
    result = s.auto_fix_drc(board, apply=True)
    assert result["history"] == [] and not result["applied"], result
    assert bool(result["baseline"]["types"]) == (flaw == "silkscreen")
    assert "reason" in result


@pytest.mark.requires_kicad
def test_requirements_are_placed_and_routed_despite_silkscreen_warnings(tmp_path):
    """The parts start on top of each other with every connection open."""
    def part(ref, lib, pins, footprint):
        return dict(lib_id=f"Device:{lib}", reference=ref, value="1k", footprint=footprint, assignments=pins)
    r, c = "Resistor_SMD:R_0603_1608Metric", "Capacitor_SMD:C_0603_1608Metric"
    specs = [part("R1", "R", {"1": "IN", "2": "MID"}, r), part("R2", "R", {"1": "MID", "2": "GND"}, r),
             part("C1", "C", {"1": "MID", "2": "GND"}, c)]
    out = s.design_from_requirements(str(tmp_path), "demo", specs, 30, 20, route=True)
    best = out["optimization"]["best"]
    assert out["optimization"]["applied"], out["optimization"]
    assert best["open_connections"] == best["errors"] == best["conflicts"] == 0


@pytest.mark.requires_kicad
def test_fix_open_then_rollback(board):
    path = Path(board)
    text = path.read_text().split('(footprint "Test"')[0]
    for ref, x in [("J1", 17), ("J2", 40)]:
        text += f"""
        (footprint "Test" (layer "F.Cu")(at {x} 23)
            (property "Reference" "{ref}" (at 0 -3)(layer "F.SilkS"))
            (pad "1" thru_hole circle (at 0 0)(size 2 2)(drill 1)(layers "*.Cu" "*.Mask")(net 1 "DP")))
        """
    path.write_text(text+")")
    initial = path.read_bytes()
    result = s.auto_fix_drc(board, iterations=2, apply=True)
    assert result.get("applied"), result
    assert result["baseline"]["open_connections"] == 1
    assert result["best"]["open_connections"] == 0
    assert initial != path.read_bytes()
    assert s.restore_checkpoint(board, result["checkpoint"])["previous"]
    assert path.read_bytes() == initial


def test_dc_limits(monkeypatch):
    monkeypatch.setattr(s, "_read_schematic_netlist", lambda *args: dict(nets=[], components=[]))
    monkeypatch.setattr(s, "simulate_spice", lambda *args: {"operating_point": {"/out": 2.5}})
    result = s.validate_circuit("demo.kicad_sch", dc_limits={"/OUT": [2, 3], "/BAD": [0, 1]})
    assert result["dc"]["/OUT"]["ok"] and not result["dc"]["/BAD"]["ok"]

@pytest.mark.requires_kicad
def test_ambiguous_parts_are_fixed(tmp_path):
    from kicad_mcp import layout_review as lr
    from test_fixture import make_board
    p = make_board(tmp_path)
    p.write_text(p.read_text().replace('"J101"', '""').replace('"J102"', '"J402"'))
    parts, area = lr.layout(p)
    assert len(parts) == 4
    assert sum(bool(part[2]) for part in parts.values()) == 3
    assert all(row["reference"] == "J401" for row in lr.propose(parts, area, [], 1, 0)["placements"])
