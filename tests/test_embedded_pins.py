"""Pins come from the sheet's own embedded symbol copy, as KiCad reads them."""

from __future__ import annotations

import pytest

from kicad_mcp import sexpr, wiring
from kicad_mcp.editor import SchematicEditor

from tidy_fixtures import blank, index, install, place  # noqa: F401 - fixtures

pytestmark = pytest.mark.requires_kicad


@pytest.fixture
def stretched(install, index, tmp_path):
    """R1 whose embedded Device:R has pin 2 moved from y=-3.81 to y=-6.35."""
    path = blank(install, tmp_path / "e.kicad_sch")
    place(index, path, "R1", (50.8, 50.8))
    editor = SchematicEditor.load(path)
    lib = sexpr.child(editor.tree, "lib_symbols")
    for pin in (p for s in sexpr.children(next(iter(sexpr.children(lib, "symbol"))), "symbol")
                for p in sexpr.children(s, "pin")):
        if sexpr.value(pin, "number") == "2":
            sexpr.child(pin, "at")[2] = -6.35
    editor.save()
    return path


def test_placements_use_the_embedded_copy(index, stretched):
    r1, = SchematicEditor.load(stretched).placements(index, "R1")
    pin2 = next(p for p in r1.pins if p.number == "2")
    assert r1.pin_point(pin2) == (50.8, 57.15)


def test_router_grid_forbids_the_embedded_pin_point(index, stretched):
    editor = SchematicEditor.load(stretched)
    grid = wiring._grid(editor, index, wiring._Net("X"))
    assert (40, 45) in grid.forbidden  # (50.8, 57.15) on the 1.27 mm grid


def test_grid_follows_a_symbol_that_moved(index, install, tmp_path):
    path = blank(install, tmp_path / "m.kicad_sch")
    place(index, path, "R1", (50.8, 50.8))
    editor = SchematicEditor.load(path)
    before = wiring._grid(editor, index, wiring._Net("X"))
    r1 = next(s for s in sexpr.children(editor.tree, "symbol"))
    for node in [r1, *sexpr.children(r1, "property")]:
        at = sexpr.child(node, "at")
        at[1] = round(float(at[1]) + 10.16, 4)

    after = wiring._grid(editor, index, wiring._Net("X"))

    assert (40, 43) in before.forbidden and (40, 43) not in after.forbidden  # old pin 2 point
    assert (48, 43) in after.forbidden  # the same pin, 10.16 mm to the right
    assert after.soft != before.soft  # its fields moved too


def test_hidden_fields_cost_nothing(index, install, tmp_path):
    path = blank(install, tmp_path / "h.kicad_sch")
    place(index, path, "R1", (50.8, 50.8))
    editor = SchematicEditor.load(path)
    shown = wiring._grid(editor, index, wiring._Net("X")).soft
    for prop in sexpr.children(next(sexpr.children(editor.tree, "symbol")), "property"):
        if prop[1] in ("Reference", "Value"):
            prop.append([sexpr.Sym("hide"), sexpr.Sym("yes")])

    assert wiring._grid(editor, index, wiring._Net("X")).soft < shown
