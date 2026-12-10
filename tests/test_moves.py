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
