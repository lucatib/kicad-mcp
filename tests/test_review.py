"""Regression cases for design tools operating on saved projects."""
from pathlib import Path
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


def test_sheet_grid_and_refusal(tmp_path, monkeypatch):
    p = tmp_path / "demo.kicad_sch"
    p.write_text('(kicad_sch (paper "A4"))')
    symbols = [SimpleNamespace(reference=f"R{i}", unit=1) for i in range(60)]
    monkeypatch.setattr(s, "_read_schematic_netlist", lambda *_: {"nets": []})
    monkeypatch.setattr(s.Schematic, "load", lambda *_: SimpleNamespace(symbols=lambda: symbols))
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
