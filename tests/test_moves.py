"""move_symbols: parts move, what is theirs goes with them, the rest is rejoined."""

from __future__ import annotations

import pytest

from kicad_mcp import moves, sexpr, tidy
from kicad_mcp.editor import SchematicEditor
from kicad_mcp.errors import ToolInputError
from kicad_mcp.moves import Move

from tidy_fixtures import (amplikt88, blank, draw, index, install, netlist,  # noqa: F401 - fixtures
                           pin1, pin2, place)

pytestmark = pytest.mark.requires_kicad

A, B, C = (50.8, 50.8), (76.2, 50.8), (101.6, 50.8)


def _plan(install, index, path, specs):
    editor = SchematicEditor.load(path)
    geom = tidy.SheetGeometry.load(editor, index, netlist(install, path))
    return editor, geom, moves.plan_moves(editor, index, geom, [Move.from_dict(s) for s in specs])


def _is_power(node) -> bool:
    return node[0] == sexpr.Sym("symbol") and any(
        p[1] == "Reference" and str(p[2]).startswith("#PWR") for p in sexpr.children(node, "property"))


@pytest.fixture
def bus(install, index, tmp_path):
    """R1, R2, R3 feet on one drawn bus; R2 joins it with a T and a junction."""
    path = blank(install, tmp_path / "m.kicad_sch")
    for ref, at in (("R1", A), ("R2", B), ("R3", C)):
        place(index, path, ref, at)
    draw(path, pin2(A), (50.8, 63.5), (101.6, 63.5), pin2(C), label="BUS", label_at=(63.5, 63.5))
    draw(path, pin2(B), (76.2, 63.5), junctions=[(76.2, 63.5)])
    return path


def test_gnd_symbol_on_a_moved_foot_is_carried(install, index, tmp_path):
    path = blank(install, tmp_path / "g.kicad_sch")
    place(index, path, "R1", A, assignments={"2": "GND"})
    place(index, path, "R2", B, assignments={"1": "SIG"})
    place(index, path, "R3", C, assignments={"1": "SIG"})

    _, _, plan = _plan(install, index, path, [{"reference": "R1", "by": [10.16, 0]}])

    assert any(_is_power(n) for n in plan.carried)
    assert plan.broken == []


def test_wire_between_two_moved_parts_is_carried(install, index, tmp_path):
    path = blank(install, tmp_path / "w.kicad_sch")
    place(index, path, "R1", A)
    place(index, path, "R2", B)
    draw(path, pin2(A), (50.8, 63.5), (76.2, 63.5), pin2(B), label="AB", label_at=(63.5, 63.5))

    _, _, plan = _plan(install, index, path, [{"reference": "R1", "by": [0, 10.16]},
                                              {"reference": "R2", "by": [0, 10.16]}])

    assert plan.broken == []
    assert sum(1 for n in plan.carried if n[0] == sexpr.Sym("wire")) == 3


def test_wire_into_a_drawn_bus_is_cut_at_the_branch(install, index, bus):
    _, _, plan = _plan(install, index, bus, [{"reference": "R2", "by": [0, -10.16]}])

    cut, = plan.broken
    assert cut.net == "/BUS"
    assert cut.pin == ("R2", "2")
    assert cut.island_point == (76.2, 63.5)
    assert len(cut.removed) == 1


@pytest.mark.parametrize("spec", [
    {"reference": "R1"},                                   # neither to nor by
    {"reference": "R1", "to": [0, 0], "by": [1, 1]},       # both
    {"reference": "R1", "by": [0, 0], "mirror": "z"},      # unknown mirror
    {"reference": "R1", "by": [0, 0], "angle": 45},        # not a right angle
])
def test_bad_move_spec_is_refused(spec):
    with pytest.raises(ToolInputError):
        Move.from_dict(spec)


def _symbol(path, ref):
    tree = sexpr.parse(path.read_text(encoding="utf-8"))
    return next(s for s in sexpr.children(tree, "symbol")
                if any(p[1] == "Reference" and p[2] == ref for p in sexpr.children(s, "property")))


def _at(path, ref):
    return tuple(float(v) for v in sexpr.values(_symbol(path, ref), "at")[:2])


def _field_at(path, ref, name):
    prop = next(p for p in sexpr.children(_symbol(path, ref), "property") if p[1] == name)
    return tuple(float(v) for v in sexpr.values(prop, "at"))


def _apply(install, index, path, specs):
    editor, geom, plan = _plan(install, index, path, specs)
    report = moves.apply_moves(editor, index, geom, plan, [Move.from_dict(s) for s in specs])
    editor.save()
    return plan, report


def test_translate_moves_symbol_fields_and_carried(install, index, tmp_path):
    path = blank(install, tmp_path / "t.kicad_sch")
    place(index, path, "R1", A, assignments={"2": "GND"})
    fx, fy, _ = _field_at(path, "R1", "Reference")

    plan, _ = _apply(install, index, path, [{"reference": "R1", "by": [10.16, 0]}])

    assert _at(path, "R1") == (round(A[0] + 10.16, 4), A[1])
    assert _field_at(path, "R1", "Reference")[:2] == (round(fx + 10.16, 4), fy)
    gnd = next(n for n in plan.carried if _is_power(n))
    assert float(sexpr.values(gnd, "at")[0]) == pytest.approx(A[0] + 10.16)


def test_rotate_keeps_fields_readable(install, index, tmp_path):
    path = blank(install, tmp_path / "r.kicad_sch")
    place(index, path, "R1", A)

    _apply(install, index, path, [{"reference": "R1", "by": [0, 0], "angle": 90}])

    assert _field_at(path, "R1", "Reference")[2] in (0, 90)
    assert float(sexpr.values(_symbol(path, "R1"), "at")[2]) == 90


def _label_reads(node):
    """The way a label's text runs from its anchor, as KiCad draws it.

    KiCad keeps text upright: 180 is drawn like 0 and 270 like 90, and the
    justification alone says to which side of the anchor it runs.
    """
    angle = float(sexpr.values(node, "at")[2]) % 180
    justify = [str(j) for j in sexpr.values(sexpr.child(node, "effects"), "justify")]
    side = -1 if "right" in justify else 1
    return (0, -side) if angle == 90 else (side, 0)


@pytest.mark.parametrize("spec", [
    {"angle": 90}, {"angle": 180}, {"angle": 270}, {"mirror": "x"}, {"angle": 90, "mirror": "y"},
])
def test_labels_on_a_turned_part_read_away_from_it(install, index, tmp_path, spec):
    path = blank(install, tmp_path / "l.kicad_sch")
    place(index, path, "R1", A, assignments={"1": "TOP", "2": "FOOT"})
    place(index, path, "R2", C, assignments={"1": "TOP", "2": "FOOT"})

    res = moves.move_and_verify(install, index, path, [{"reference": "R1", "by": [0, 0], **spec}])

    assert res["written"], res
    tree = sexpr.parse(path.read_text(encoding="utf-8"))
    near = [n for n in sexpr.children(tree, "label") if abs(float(sexpr.values(n, "at")[0]) - A[0]) < 12]
    assert len(near) == 2
    for label in near:
        x, y = (float(v) for v in sexpr.values(label, "at")[:2])
        away = (1 if x > A[0] else -1, 0) if y == A[1] else (0, 1 if y > A[1] else -1)
        assert _label_reads(label) == away, sexpr.dumps(label)


def test_landing_on_other_net_is_refused(install, index, bus):
    place(index, bus, "R4", (127.0, 50.8))
    before = bus.read_bytes()
    editor, geom, plan = _plan(install, index, bus, [{"reference": "R4", "to": [63.5, 67.31]}])

    with pytest.raises(ToolInputError, match="lands on"):
        moves.apply_moves(editor, index, geom, plan, [Move.from_dict({"reference": "R4", "to": [63.5, 67.31]})])
    assert bus.read_bytes() == before


def test_overlapping_another_part_is_refused(install, index, bus):
    with pytest.raises(ToolInputError, match="overlaps"):
        _apply(install, index, bus, [{"reference": "R1", "to": [77.47, 50.8]}])  # pins clear, bodies not


# --- reconnecting and verifying --------------------------------------------


def _nodes(path, kind):
    tree = sexpr.parse(path.read_text(encoding="utf-8"))
    return {sexpr.dumps(n) for n in sexpr.children(tree, kind)}


def _junctions(path):
    tree = sexpr.parse(path.read_text(encoding="utf-8"))
    return {tuple(float(v) for v in sexpr.values(j, "at")[:2]) for j in sexpr.children(tree, "junction")}


def _geom(install, index, path):
    return tidy.SheetGeometry.load(SchematicEditor.load(path), index, netlist(install, path))


def test_moved_part_rejoins_its_bus_with_a_junction(install, index, bus):
    res = moves.move_and_verify(install, index, bus, [{"reference": "R2", "by": [0, -10.16]}])

    assert res["written"], res
    assert res["fallbacks"] == []
    assert (76.2, 63.5) in _junctions(bus)


def test_drawing_outside_cut_runs_is_unchanged(install, index, bus):
    before = _nodes(bus, "wire")
    stub = {w for w in before if "76.2 54.61" in w}  # R2's run to the bus

    moves.move_and_verify(install, index, bus, [{"reference": "R2", "by": [0, -10.16]}])

    assert before - stub <= _nodes(bus, "wire")


def test_cut_from_shared_gnd_gets_its_own_symbol(install, index, tmp_path):
    path = blank(install, tmp_path / "g.kicad_sch")
    place(index, path, "R1", A, assignments={"2": "GND"})
    place(index, path, "R2", B)
    draw(path, pin2(A), (50.8, 63.5), (76.2, 63.5), pin2(B))

    old = {str(p[2]) for s in sexpr.children(sexpr.parse(path.read_text(encoding="utf-8")), "symbol")
           for p in sexpr.children(s, "property") if p[1] == "Reference"}

    res = moves.move_and_verify(install, index, path, [{"reference": "R2", "by": [25.4, 0]}])

    assert res["written"], {k: v for k, v in res.items() if not k.startswith("audit")}
    assert res["power_symbols_added"] == 1
    tree = sexpr.parse(path.read_text(encoding="utf-8"))
    for s in sexpr.children(tree, "symbol"):
        ref = next(str(p[2]) for p in sexpr.children(s, "property") if p[1] == "Reference")
        if _is_power(s) and ref not in old:  # hanging down, its name reads level beneath it
            value = next(p for p in sexpr.children(s, "property") if p[1] == "Value")
            assert (float(sexpr.values(value, "at")[2]) + float(sexpr.values(s, "at")[2])) % 180 == 0


def _power_boxes(path, index):
    """Body and value boxes of every power symbol in the file."""
    from kicad_mcp.editor import _embedded_definitions
    from kicad_mcp.moves import _power_extent, _placed_unit

    tree = sexpr.parse(path.read_text(encoding="utf-8"))
    embedded = _embedded_definitions(tree)
    out = []
    for s in sexpr.children(tree, "symbol"):
        if _is_power(s):
            placed = _placed_unit(index, embedded, s)
            value = next(p for p in sexpr.children(s, "property") if p[1] == "Value")
            out.append(_power_extent(index, placed, s, value))
    return out


def test_new_power_symbol_keeps_clear_of_text(install, index, tmp_path):
    from kicad_mcp.editor import _intersects, _text_box

    path = blank(install, tmp_path / "gc.kicad_sch")
    place(index, path, "R1", A, assignments={"2": "GND"})
    place(index, path, "R2", B)
    draw(path, pin2(A), (50.8, 63.5), (76.2, 63.5), pin2(B))
    editor = SchematicEditor.load(path)
    builder = editor._builder()
    builder.add_text("NOTE", (99.06, 58.42), 1.27)  # right under R2's foot once it moves
    editor._merge(builder)
    editor.save()

    res = moves.move_and_verify(install, index, path, [{"reference": "R2", "by": [25.4, 0]}])

    assert res["written"], {k: v for k, v in res.items() if not k.startswith("audit")}
    note = _text_box(99.06, 58.42, 0, "NOTE")
    assert not any(_intersects(box, note) for boxes in _power_boxes(path, index) for box in boxes)


def test_power_symbol_with_no_clear_spot_is_wired_back(install, index, tmp_path, monkeypatch):
    path = blank(install, tmp_path / "gw.kicad_sch")
    place(index, path, "R1", A, assignments={"2": "GND"})
    place(index, path, "R2", B)
    draw(path, pin2(A), (50.8, 63.5), (76.2, 63.5), pin2(B))
    monkeypatch.setattr(moves, "_power_spot", lambda *a, **k: None)

    res = moves.move_and_verify(install, index, path, [{"reference": "R2", "by": [25.4, 0]}])

    assert res["written"], {k: v for k, v in res.items() if not k.startswith("audit")}
    assert res["power_symbols_added"] == 0 and res["added_wires"] > 0


def test_only_the_cut_island_is_joined(install, index, tmp_path):
    path = blank(install, tmp_path / "i.kicad_sch")
    for ref, at in (("R1", A), ("R2", B), ("R3", (127.0, 50.8)), ("R4", (152.4, 50.8))):
        place(index, path, ref, at)
    draw(path, pin2(A), (50.8, 63.5), (76.2, 63.5), pin2(B), label="N", label_at=(63.5, 63.5))
    draw(path, pin2((127.0, 50.8)), (127.0, 63.5), (152.4, 63.5), pin2((152.4, 50.8)),
         label="N", label_at=(139.7, 63.5))

    res = moves.move_and_verify(install, index, path, [{"reference": "R2", "by": [0, -12.7]}])

    assert res["written"], res
    assert len(_geom(install, index, path).net_pieces("/N")) == 2


def test_global_net_fallback_is_a_global_label(install, index, tmp_path, monkeypatch):
    path = blank(install, tmp_path / "gl.kicad_sch")
    for ref, at in (("R1", A), ("R2", B), ("R3", C)):
        place(index, path, ref, at)
    draw(path, pin2(A), (50.8, 63.5), (101.6, 63.5), pin2(C))
    draw(path, pin2(B), (76.2, 63.5), junctions=[(76.2, 63.5)])
    editor = SchematicEditor.load(path)
    builder = editor._builder()
    builder.add_global_label("GB", (63.5, 63.5))
    editor._merge(builder)
    editor.save()
    monkeypatch.setattr(moves, "route_islands", lambda *a, **k: None)

    res = moves.move_and_verify(install, index, path, [{"reference": "R2", "by": [0, -10.16]}])

    assert res["fallbacks"][0]["kind"] == "global_label"
    assert res["verification"].startswith("passed"), res


def test_swap_two_parts_in_one_call(install, index, tmp_path):
    path = blank(install, tmp_path / "sw.kicad_sch")
    R3, R4 = (25.4, 50.8), (101.6, 50.8)
    for ref, at in (("R1", A), ("R2", B), ("R3", R3), ("R4", R4)):
        place(index, path, ref, at)
    draw(path, pin2(A), (50.8, 63.5), (25.4, 63.5), pin2(R3), label="X", label_at=(38.1, 63.5))
    draw(path, pin2(B), (76.2, 71.12), (101.6, 71.12), pin2(R4), label="Y", label_at=(88.9, 71.12))

    res = moves.move_and_verify(install, index, path, [{"reference": "R1", "to": list(B)},
                                                       {"reference": "R2", "to": list(A)}])

    assert res["written"], {k: v for k, v in res.items() if not k.startswith("audit")}


def test_swap_two_units_in_one_call(install, index, tmp_path):
    path = blank(install, tmp_path / "units.kicad_sch")
    for unit, at in enumerate((A, C), 1):
        editor = SchematicEditor.load(path)
        editor.place_symbol(index, "Valve:ECC83", {"A": f"OUT{unit}"}, reference="V2",
                            value="ECC83", unit=unit, at=at)
        editor.save()
    before = netlist(install, path)
    assert {n["name"] for n in before["nets"]} >= {"/OUT1", "/OUT2"}
    result = moves.move_and_verify(install, index, path, [
        {"reference": "V2", "unit": 1, "to": list(C)},
        {"reference": "V2", "unit": 2, "to": list(A)}])
    assert result["written"] and result["verification"].startswith("passed")
    assert {p.unit: (p.x, p.y) for p in SchematicEditor.load(path).placements(index, "V2")} == {1: C, 2: A}
    assert netlist(install, path)["nets"] == before["nets"]


def test_swap_onto_a_branch_point_of_another_net_is_refused(install, index, amplikt88):
    # V2A's anode pin is itself a branch of LTP_A1: that drawing stays, and
    # V2B's anode (LTP_A2) would land on it.
    path = amplikt88 / "amplikt88.kicad_sch"
    before = path.read_bytes()
    units = {p.unit: (p.x, p.y) for p in SchematicEditor.load(path).placements(index, "V2")}

    with pytest.raises(ToolInputError, match="lands on a wire of /LTP_A1"):
        moves.move_and_verify(install, index, path, [
            {"reference": "V2", "unit": 1, "to": list(units[2])},
            {"reference": "V2", "unit": 2, "to": list(units[1])}])
    assert path.read_bytes() == before


def test_tool_writes_and_shows_before_and_after(bus):
    from kicad_mcp import server

    report, before, after = server.move_symbols(str(bus), [{"reference": "R2", "by": [0, -10.16]}])

    assert report["written"] and before.data[:4] == after.data[:4] == b"\x89PNG"


def test_walk_stops_before_a_wire_carrying_a_label(install, index, tmp_path):
    path = blank(install, tmp_path / "lw.kicad_sch")
    place(index, path, "R1", A)
    place(index, path, "R2", B)
    draw(path, pin2(A), (50.8, 63.5), (76.2, 63.5), pin2(B), label="N", label_at=(63.5, 63.5))

    _, _, plan = _plan(install, index, path, [{"reference": "R2", "by": [0, -12.7]}])

    cut, = plan.broken
    assert cut.island_point == (76.2, 63.5) and len(cut.removed) == 1


# --- moves that leave pins where they were ---------------------------------


def test_a_move_that_moves_nothing_is_refused(install, index, bus):
    before = bus.read_bytes()

    with pytest.raises(ToolInputError, match="already"):
        moves.move_and_verify(install, index, bus, [{"reference": "R2", "to": list(B)}])
    assert bus.read_bytes() == before


def test_a_pin_that_stays_put_keeps_its_wiring(install, index, bus):
    # Turned a quarter about its pin 2: pin 2 stays at (76.2, 54.61) on its run to the bus.
    stub = {w for w in _nodes(bus, "wire") if "76.2 54.61" in w}

    res = moves.move_and_verify(install, index, bus, [{"reference": "R2", "to": [72.39, 54.61], "angle": 90}])

    assert res["written"], {k: v for k, v in res.items() if not k.startswith("audit")}
    assert stub <= _nodes(bus, "wire")
    assert res["added_wires"] == 0 and res["fallbacks"] == []
    assert _junctions(bus) == {(76.2, 63.5)}


def test_fallback_label_keeps_clear_of_other_text(install, index, bus, monkeypatch):
    from kicad_mcp.editor import _intersects, _text_box

    editor = SchematicEditor.load(bus)
    builder = editor._builder()
    builder.add_label("OTHER", (76.2, 48.26), 270, ["right", "bottom"])  # where R2's fallback label would read
    editor._merge(builder)
    editor.save()
    monkeypatch.setattr(moves, "route_islands", lambda *a, **k: None)

    res = moves.move_and_verify(install, index, bus, [{"reference": "R2", "by": [0, -10.16]}])

    assert res["written"] and res["fallbacks"], {k: v for k, v in res.items() if not k.startswith("audit")}
    tree = sexpr.parse(bus.read_text(encoding="utf-8"))
    other = next(lab for lab in sexpr.children(tree, "label") if str(lab[1]) == "OTHER")
    other_box = _text_box(*(float(v) for v in sexpr.values(other, "at")[:3]), "OTHER")
    fallback = [lab for lab in sexpr.children(tree, "label")
                if str(lab[1]) == "BUS" and tuple(float(v) for v in sexpr.values(lab, "at")[:2]) != (63.5, 63.5)]
    box = _text_box(*(float(v) for v in sexpr.values(fallback[0], "at")[:3]), "BUS")
    assert not _intersects(box, other_box)
