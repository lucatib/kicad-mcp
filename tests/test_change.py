"""change_symbols: another library symbol for a placed part, its connections kept."""

from __future__ import annotations

import pytest

from kicad_mcp import change, rails, server, sexpr, tidy, wiring
from kicad_mcp.editor import SchematicEditor, _reference
from kicad_mcp.errors import ToolInputError

from tidy_fixtures import blank, draw, index, install, netlist, pin1, pin2, place  # noqa: F401 - fixtures

pytestmark = pytest.mark.requires_kicad

BOX = "Connector_Generic:Conn_01x03"  # pins 1, 2, 3 all on the left: a generic box
PMOS, NPN = "Transistor_FET:TP0610T", "Transistor_BJT:Q_NPN_BEC"  # 1 gate, 2 source, 3 drain; 1 base, 2 emitter


@pytest.fixture
def stage(install, index, tmp_path):  # noqa: F811
    """A high-side switch drawn with boxes: Q2 pulls the gate of Q1 down through R1."""
    path = blank(install, tmp_path / "s.kicad_sch")
    place(index, path, "Q1", (127.0, 50.8), BOX, {"1": "GATE", "2": "+12V", "3": "LOAD"})
    place(index, path, "Q2", (50.8, 50.8), BOX, {"1": "DRIVE", "2": "GND", "3": "PULL"})
    place(index, path, "R1", (88.9, 101.6), "Device:C", {"1": "GATE", "2": "PULL"})
    place(index, path, "R2", (152.4, 101.6), "Device:C", {"1": "GATE", "2": "+12V"})
    place(index, path, "R3", (38.1, 101.6), "Device:C", {"1": "DRIVE", "2": "GND"})
    place(index, path, "R4", (215.9, 101.6), "Device:C", {"1": "LOAD"})  # pin 2 free
    place(index, path, "C1", (177.8, 50.8), "Connector_Generic:Conn_01x02", {"1": "+12V", "2": "GND"})
    return path


def _connected(install, path):
    return {n["name"]: {(x["reference"], x["pin"]) for x in n["nodes"]} for n in netlist(install, path)["nets"]}


def _symbols(path):
    return {_reference(s): s for s in sexpr.children(SchematicEditor.load(path).tree, "symbol")}


def _uuids(path):
    return {r: sexpr.value(s, "uuid") for r, s in _symbols(path).items() if not r.startswith("#")}


def test_real_symbols_for_boxes(install, index, stage):  # noqa: F811
    before, uuids = _connected(install, stage), _uuids(stage)

    result = server.change_symbols(str(stage), [
        {"references": ["Q1"], "lib_id": PMOS}, {"references": ["Q2"], "lib_id": NPN},
        {"references": ["R*"], "lib_id": "Device:R"}, {"references": "C1", "lib_id": "Device:C_Polarized"}])

    assert result["written"] and result["laid_out"], result
    assert result["changed"]["Device:R"] == ["R1", "R2", "R3", "R4"]
    assert _connected(install, stage) == before
    assert _uuids(stage) == uuids  # the board still finds its parts
    assert {r: sexpr.value(s, "lib_id") for r, s in _symbols(stage).items() if not r.startswith("#")} == {
        "Q1": PMOS, "Q2": NPN, "R1": "Device:R", "R2": "Device:R", "R3": "Device:R",
        "R4": "Device:R",
        "C1": "Device:C_Polarized"}
    pins = tidy.SheetGeometry.load(SchematicEditor.load(stage), index, netlist(install, stage)).pins
    assert pins["Q1", "2"][1] == (0, -1) and pins["Q1", "3"][1] == (0, 1)  # the P-MOSFET's source is up
    assert pins["Q2", "2"][1] == (0, 1)
    assert pins["C1", "1"][1] == (0, -1)
    assert all(0 < x < 297 and 0 < y < 210 for (x, y), _ in pins.values())  # nothing left parked


def test_the_last_change_wins_and_unknown_names_are_refused(stage):
    tree = SchematicEditor.load(stage).tree
    assert change.resolve(tree, [{"references": ["R*"], "lib_id": "a:B"}, {"references": ["R2"], "lib_id": "a:C"}]) == {
        "R1": "a:B", "R2": "a:C", "R3": "a:B", "R4": "a:B"}
    for bad in ([], [{"references": ["R9"], "lib_id": "a:B"}], [{"references": ["R1"]}]):
        with pytest.raises(ToolInputError):
            change.resolve(tree, bad)


def test_pins_in_the_same_places_keep_the_drawing(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "s.kicad_sch")
    place(index, path, "R1", (50.8, 50.8))
    place(index, path, "R2", (76.2, 50.8))
    draw(path, pin2((50.8, 50.8)), (50.8, 63.5), (76.2, 63.5), pin2((76.2, 50.8)), label="A", label_at=(55.88, 63.5))
    wires = len(list(sexpr.children(SchematicEditor.load(path).tree, "wire")))
    before = _connected(install, path)

    result = server.change_symbols(str(path), [{"references": ["R1"], "lib_id": "Device:R_US"}])

    assert result["written"] and not result["laid_out"], result
    assert _connected(install, path) == before
    symbols = _symbols(path)
    assert sexpr.values(symbols["R1"], "at")[:2] == [50.8, 50.8]
    assert [sexpr.value(symbols[r], "lib_id") for r in ("R1", "R2")] == ["Device:R_US", "Device:R"]
    assert len(list(sexpr.children(SchematicEditor.load(path).tree, "wire"))) == wires


@pytest.mark.parametrize("lib_id, why", [("Device:R", "no pin 3"), ("Device:Nothing_Such", "Nothing_Such"),
                                         ("Amplifier_Operational:LM358", "several units")])
def test_a_symbol_that_does_not_fit_changes_nothing(stage, lib_id, why):
    text = stage.read_text(encoding="utf-8")

    result = server.change_symbols(str(stage), [{"references": ["Q1"], "lib_id": lib_id}])

    assert why in result["message"]
    assert stage.read_text(encoding="utf-8") == text


def test_dry_run_writes_nothing(stage):
    text = stage.read_text(encoding="utf-8")
    result = server.change_symbols(str(stage), [{"references": ["R*"], "lib_id": "Device:R_US"}], dry_run=True)
    assert result["verification"].startswith("passed") and not result["written"]
    assert stage.read_text(encoding="utf-8") == text


def test_only_names_made_from_pins_may_change():
    def nets(**named):
        return {"nets": [{"name": n, "nodes": [{"reference": r, "pin": p} for r, p in on]} for n, on in named.items()]}

    a = nets(**{"Net-(Q1-Pad1)": [("Q1", "1"), ("R1", "1")], "/OUT": [("Q1", "3")]})
    renamed = nets(**{"Net-(Q1-B)": [("Q1", "1"), ("R1", "1")], "/OUT": [("Q1", "3")]})
    moved = nets(**{"Net-(Q1-B)": [("Q1", "1")], "/OUT": [("Q1", "3")]})
    label = nets(**{"Net-(Q1-B)": [("Q1", "1"), ("R1", "1")], "/OTHER": [("Q1", "3")]})
    assert wiring._connectivity_diff(a, renamed) and not wiring._connectivity_diff(a, renamed, same_pin_names=False)
    assert wiring._connectivity_diff(a, moved, same_pin_names=False)
    assert wiring._connectivity_diff(a, label, same_pin_names=False)


def test_between_two_supplies_the_larger_one_is_on_top(index):  # noqa: F811
    from kicad_mcp.generator import PlacedSymbol
    lib_id = "Transistor_FET:TP0610T"  # 2 source, 3 drain
    new = PlacedSymbol("Q1", "", lib_id, x=0.0, y=0.0, angle=0.0, unit=1, uuid="", pins=index.pins(lib_id))
    source = next(p for p in new.pins if p.number == "2")
    for nets, way in (({"2": "+12V", "3": "12V_SW"}, -1), ({"2": "12V_SW", "3": "+12V"}, 1)):
        on = {("Q1", n): net for n, net in nets.items()} | {("R1", "1"): "+12V", ("R2", "1"): "+12V"}
        assert round(change._faced(new, on, ()).pin_outward(source)[1]) == way


def test_texts_keep_clear_of_the_pins_of_a_pin_header(install, index, tmp_path):  # noqa: F811
    from kicad_mcp import wiring
    from kicad_mcp.editor import _embedded_definitions, _placed_unit
    path = blank(install, tmp_path / "j.kicad_sch")
    place(index, path, "J1", (101.6, 76.2), "Connector_Generic:Conn_01x04",
          {"1": "+5V", "2": "SWDIO", "3": "GND", "4": "SWCLK"})

    result = server.change_symbols(str(path), [{"references": ["J1"], "lib_id": "Connector:Conn_01x04_Pin"}])

    assert result["written"], result
    tree = SchematicEditor.load(path).tree
    part = _symbols(path)["J1"]
    placed = _placed_unit(index, _embedded_definitions(tree), part)
    rows = [placed.pin_point(p)[1] for p in placed.pins]
    for prop in rails._fields(part):
        _, top, _, foot = wiring.field_box(placed, prop)
        assert foot < min(rows) or top > max(rows), prop[2]
