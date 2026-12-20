"""Regression cases for design tools operating on saved projects."""
from types import SimpleNamespace

import pytest

from kicad_mcp import optimizer, server as s


@pytest.mark.requires_kicad
def test_unknown_pin_rolls_back(tmp_path):
    part = dict(lib_id="Device:R", reference="R1", assignments={"99": "IN"},
                footprint="Resistor_SMD:R_0603_1608Metric")
    result = s.design_from_requirements(str(tmp_path), "bad", [part], 40, 30)
    assert "99" in result.get("message", "") and "R1" in result["message"]
    assert not list(tmp_path.iterdir())
    part["assignments"] = {"1": "IN"}
    assert "sync" in s.design_from_requirements(str(tmp_path), "bad", [part], 40, 30)


@pytest.mark.requires_kicad
def test_opposite_faces_and_courtyards(tmp_path):
    from test_fixture import make_board
    p = make_board(tmp_path)
    text = p.read_text().rstrip()[:-1]
    for ref, side, x in [("A1", "F", 20), ("B1", "B", 20), ("A2", "F", 23)]:
        text += f"""(footprint "Test" (layer "{side}.Cu")(at {x} 30)
            (property "Reference" "{ref}" (at 0 0)(layer "{side}.SilkS"))
            (fp_rect (start -1 -1)(end 1 1)(stroke(width 0.05)(type default))(fill no)(layer "{side}.CrtYd"))
            (fp_rect (start -3 -3)(end 3 3)(stroke(width 0.05)(type default))(fill no)(layer "{side}.Fab")))"""
    p.write_text(text+")")
    result = s.compare_placement(str(p), [dict(reference="A2", x=21, y=30)], 0)
    assert not result["before"]["collisions"]
    assert [set(pair) for pair in result["after"]["collisions"]] == [{"A1", "A2"}]


@pytest.mark.requires_kicad
def test_sheet_grid_and_refusal(tmp_path, monkeypatch):
    p = tmp_path / "demo.kicad_sch"
    p.write_text('(kicad_sch (paper "A4"))')
    symbols = [SimpleNamespace(reference=f"R{i}", unit=1, uuid=str(i)) for i in range(60)]
    monkeypatch.setattr(s, "_read_schematic_netlist", lambda *_: {"nets": []})
    monkeypatch.setattr(s.Schematic, "symbols", lambda *_: symbols)
    monkeypatch.setattr(s, "move_symbols", lambda *a, **k: {"written": False, "verification": "failed: ERC"})
    result = s.auto_layout_schematic(str(p), apply=True)
    assert len(result["moves"]) == 60
    assert all(0 < x < 297 and 0 < y < 210 for x, y in (m["to"] for m in result["moves"]))
    assert not result["applied"] and "ERC" in result["reason"]


def test_reload_after_publish_and_restore(tmp_path, monkeypatch):
    p = tmp_path / "demo.kicad_pcb"
    p.write_bytes(b"old")
    (tmp_path / ("~"+p.name+".lck")).touch()
    monkeypatch.setattr(s.notify, "show", lambda *_: False)
    out = optimizer.publish(p, b"old", b"new")
    restored = s.restore_checkpoint(str(p), out["checkpoint"])
    assert "kicad_reload" in out and "kicad_reload" in restored


def test_missing_checkpoint_file(tmp_path):
    result = s.create_checkpoint(str(tmp_path / "absent.kicad_pcb"))
    assert "absent" in result["message"] and "Could not reach KiCad" not in result["message"]


def test_rails_and_classification(monkeypatch):
    rails = ["+3.3V", "+1.8V", "VDDA", "VDDIO", "VDD_3V3", "VBAT"]
    data = dict(components=[dict(reference="U"+str(i), value=v) for i, v in enumerate(["7805", "LT1373", "?"])],
                nets=[dict(name=n, nodes=[dict(reference="U0", pin=str(i))])
                      for i, n in enumerate(rails+["unconnected-(U0-SDA)"])])
    monkeypatch.setattr(s, "_read_schematic_netlist", lambda *_: data)
    assert len(s.check_missing_components("x")["suspected"]) == len(rails)
    lines = s.explain_circuit("x")["explanation"]
    assert all("power supply" in line for line in lines[:2])
    assert "likely unclassified" not in lines[2]


@pytest.mark.parametrize("fn,args", [(s.calculate_component_values, ("divider", {})), (s.power_budget, ([{}],))])
def test_missing_values(fn, args):
    out = fn(*args)
    assert "traceback" not in out and "message" in out


@pytest.mark.requires_kicad
def test_zero_power_and_unknown_ref(tmp_path):
    from test_fixture import make_board
    p = str(make_board(tmp_path))
    assert s.thermal_map(p, {"J101": 0})["peak_c"] == 25
    out = s.thermal_map(p, {"NO": 1})
    assert "NO" in out["message"] and "traceback" not in out


def test_temp_cleanup(tmp_path, monkeypatch):
    import tempfile
    from kicad_mcp import analysis, fab
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(analysis, "find_ngspice", lambda: "mock")
    monkeypatch.setattr(analysis.kcli, "run_cli", lambda *a, **k: {})
    with pytest.raises(analysis.ToolInputError):
        analysis.simulate(None, "demo.kicad_sch")
    monkeypatch.setattr(s, "install", lambda: None)
    monkeypatch.setattr(fab, "export_pcb", lambda *_: {"stats": {"ok": True}})
    s.board_statistics("demo.kicad_pcb")
    assert not list(tmp_path.iterdir())


def test_wirelength_regression():
    from kicad_mcp import layout_review as lr
    import shapely as g
    parts = {"J1": ((10, 10), g.box(9, 9, 11, 11), False, [("A", (10, 10))]),
             "C1": ((13, 10), g.box(12, 9, 14, 11), True, [("A", (13, 10))])}
    # A requested extra margin alone should not justify longer wiring.
    out = lr.propose(parts, g.box(0, 0, 25, 25), [], 1, 1.1)
    assert out["before"]["collisions"]
    assert out["after"]["hpwl_mm"] <= out["before"]["hpwl_mm"]
    assert not out["complete"] and out["reason"]


@pytest.mark.requires_kicad
def test_unresolved_footprint_leaves_no_project(tmp_path):
    part = dict(lib_id="Device:R", reference="R1", assignments={"1": "IN"},
                footprint="Resistor_SMD:NoSuchFootprint")
    result = s.design_from_requirements(str(tmp_path), "bad", [part], 40, 30)
    assert "R1" in result.get("message", "") and not list(tmp_path.iterdir())


def test_new_short_does_not_replace_an_old_one():
    from test_design_workflow import _score
    before = _score(errors=1, error_items={"short on A": 1}, conflicts=1)
    after = _score(errors=1, error_items={"short on B": 1})
    assert optimizer.rejection(after, before)


@pytest.mark.requires_kicad
def test_layout_uses_embedded_symbol_size(tmp_path, monkeypatch):
    from kicad_mcp import editor
    project = s.create_project(str(tmp_path), "large")
    p = project["schematic"]
    s.add_symbol_to_schematic(p, lib_id="Device:R", reference="R1", assignments={}, x=80, y=80)
    monkeypatch.setattr(editor, "_local_points", lambda *a, **k: [(-22, -22), (22, 22)])
    monkeypatch.setattr(s, "move_symbols", lambda *a, **k: {"written": False, "verification": "passed"})
    result = s.auto_layout_schematic(p)
    assert result.get("moves") and min(result["moves"][0]["to"]) >= 22 + editor.PAGE_INSET, result
