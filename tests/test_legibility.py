"""Sheets that read at first sight: the measure, the layout that must satisfy it, and the tools that draw them."""

from __future__ import annotations

import re

import pytest
from tidy_fixtures import blank, draw, index, install, netlist, pin1, pin2, place  # noqa: F401

from kicad_mcp import legibility, rails, server, sexpr, verify
from kicad_mcp.editor import SchematicEditor, _reference

CONN = "Connector_Generic:"


def _review(index, path):  # noqa: F811
    return legibility.review(SchematicEditor.load(path), index)


def _nets(install, path):  # noqa: F811
    return {n["name"]: {(x["reference"], x["pin"]) for x in n["nodes"]} for n in netlist(install, path)["nets"]}


def _symbol(path, ref):
    return next(s for s in sexpr.children(SchematicEditor.load(path).tree, "symbol") if _reference(s) == ref)


# --- the measure ---------------------------------------------------------------


def test_text_on_text_and_on_a_wire_is_found_once(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "s.kicad_sch")
    editor = SchematicEditor.load(path)
    builder = editor._builder()
    builder.add_label("SIGNAL", (50.8, 50.8))
    builder.add_label("OTHER", (53.34, 50.8))
    builder.add_label("ALONE", (50.8, 76.2))
    builder.add_text("struck out", (101.6, 50.8), size=1.27)
    builder.add_wire((96.52, 50.8), (121.92, 50.8))
    editor._merge(builder)
    editor.save()

    found = _review(index, path)

    assert found["totals"] == {"overlaps": 2, "backwards": 0}
    assert sorted(o["what"] for o in found["overlaps"]) == [["a wire", "note struck out"], ["label OTHER", "label SIGNAL"]]


def test_a_part_drawn_right_to_left_is_backwards(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "q.kicad_sch")
    for ref, x, mirror in (("Q1", 50.8, None), ("Q2", 101.6, "y")):
        editor = SchematicEditor.load(path)
        editor.place_symbol(index, "Transistor_BJT:BC817", {}, reference=ref, at=(x, 50.8), mirror=mirror)
        editor.save()
    assert _review(index, path)["backwards"] == ["Q2"]


def test_a_label_on_its_own_wire_reads(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "w.kicad_sch")
    draw(path, (50.8, 50.8), (76.2, 50.8), label="NET", label_at=(53.34, 50.8))
    assert _review(index, path)["totals"]["overlaps"] == 0


def test_the_audit_reports_it_with_kicads_own_picture(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "a.kicad_sch")
    place(index, path, "R1", (50.8, 50.8), assignments={"1": "A", "2": "GND"})
    report, picture = server.schematic_audit(str(path))
    assert report["legibility"]["totals"] == {"overlaps": 0, "backwards": 0}
    assert picture.data.startswith(b"\x89PNG")


# --- the layout ------------------------------------------------------------------

HUB = [  # a supply, an opto output, a clamped input, a switched load and a connector
    (CONN + "Conn_01x04", "J1", {"1": "V_RAW", "2": "GND", "3": "STOP_IN", "4": "OPTO_C"}, "Supply"),
    ("Diode:SS34", "D1", {"A": "V_RAW", "K": "V_PROT"}, "Supply"),
    ("Device:C", "C1", {"1": "V_PROT", "2": "GND"}, "Supply"),
    ("Converter_DCDC:TSR_1-2450", "U1", {"Vin": "V_PROT", "GND": "GND", "Vout": "+5V"}, "Supply"),
    ("Device:C_Polarized", "C2", {"1": "+5V", "2": "GND"}, "Supply"),
    ("Device:R", "R1", {"1": "PULSE", "2": "OPTO_A"}, "Output"),
    ("Isolator:PC817", "U2", {"1": "OPTO_A", "2": "GND", "3": "GND", "4": "OPTO_C"}, "Output"),
    ("Device:R", "R2", {"1": "STOP_IN", "2": "STOP"}, "Input"),
    ("Diode:BAT54S", "D2", {"1": "GND", "2": "+3V3", "3": "STOP"}, "Input"),
    ("Device:C", "C3", {"1": "STOP", "2": "GND"}, "Input"),
    ("Device:R", "R3", {"1": "TONE", "2": "BASE"}, "Load"),
    ("Transistor_BJT:BC817", "Q1", {"B": "BASE", "E": "GND", "C": "LOAD_N"}, "Load"),
    ("Device:Buzzer", "BZ1", {"1": "LOAD_P", "2": "LOAD_N"}, "Load"),
    ("Device:R", "R4", {"1": "+5V", "2": "LOAD_P"}, "Load"),
    ("Diode:1N4148W", "D3", {"A": "LOAD_N", "K": "+5V"}, "Load"),
    (CONN + "Conn_01x07", "J2", {"1": "+3V3", "2": "GND", "3": "+5V", "4": "PULSE", "5": "TONE", "6": "STOP", "7": "GND"}, "Logic"),
]


@pytest.fixture(scope="module")
def hub(install, tmp_path_factory):  # noqa: F811
    path = blank(install, tmp_path_factory.mktemp("hub") / "hub.kicad_sch")
    result = server.draw_circuit(str(path), [
        {"lib_id": lib, "reference": ref, "assignments": nets, "block": block} for lib, ref, nets, block in HUB],
        notes=[{"text": "3 mA at 5 V", "block": "Output"}])
    assert result.get("written"), result
    return path, result


def test_a_whole_circuit_reads_at_the_first_attempt(hub):
    _, result = hub
    assert result["legibility"] == {"totals": {"overlaps": 0, "backwards": 0}, "overlaps": [], "backwards": []}
    assert result["layout"]["audit_after"]["crossings"] == 0
    assert result["layout"]["left_as_names"] == []


def test_every_part_is_connected_as_asked(install, hub):  # noqa: F811
    nets = {name.lstrip("/"): pins for name, pins in _nets(install, hub[0]).items()}
    assert {r for r, _ in nets["GND"]} == {"J1", "J2", "C1", "C2", "C3", "U1", "U2", "D2", "Q1"}
    assert {r for r, _ in nets["LOAD_N"]} == {"Q1", "BZ1", "D3"}
    assert {r for r, _ in nets["STOP"]} == {"R2", "D2", "C3", "J2"}


def test_inputs_come_from_the_left_and_the_output_capacitor_stands_by_its_regulator(index, hub):  # noqa: F811
    editor = SchematicEditor.load(hub[0])
    x = {r: editor.placements(index, r)[0].x for r in ("R2", "D2", "U1", "C2", "D1", "R3", "Q1", "BZ1")}
    assert x["R2"] < x["D2"]
    assert x["D1"] < x["U1"] < x["C2"]
    assert x["R3"] < x["Q1"] < x["BZ1"]
    assert any({"U1", "C2"} <= set(stage) for stage in hub[1]["layout"]["stages"])


def test_grounds_hang_down_and_supplies_stand_up_or_lie_on_a_side_pin(index, hub):  # noqa: F811
    tree = SchematicEditor.load(hub[0]).tree
    drawn = [s for s in sexpr.children(tree, "symbol") if (_reference(s) or "").startswith("#PWR")]
    level = [s for s in drawn if float(sexpr.values(s, "at")[2]) % 180 == 0]
    assert len(level) >= len(drawn) - 2


def test_the_note_is_in_its_block(hub):
    boxes = {title: box for title, box in _titles(hub[0]).items()}
    x0, y0, x1, y1 = boxes["Output"]
    at = hub[1]["notes"][0]["position"]
    assert x0 < at["x"] < x1 and y0 < at["y"] < y1


def _titles(path):
    from kicad_mcp import draw as draw_mod
    return draw_mod._titled(SchematicEditor.load(path).tree)


def test_a_mirror_that_turned_the_signal_round_is_undone(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "m.kicad_sch")
    editor = SchematicEditor.load(path)
    editor.place_symbol(index, "Transistor_BJT:BC817", {"B": "IN", "E": "GND", "C": "OUT"}, reference="Q1",
                        at=(101.6, 50.8), mirror="y")
    editor.save()
    before = _nets(install, path)
    result = server.auto_layout_schematic(str(path), mode="rails", apply=True)
    assert result["applied"], result
    assert sexpr.child(_symbol(path, "Q1"), "mirror") is None
    assert result["verification"]["legibility"]["totals"] == {"overlaps": 0, "backwards": 0}
    assert _nets(install, path) == before


def test_connectors_that_pass_signals_on_face_each_other_wired(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "t.kicad_sch")
    nets = {"1": "GND", "2": "V_RAW", "3": "CH_1", "4": "CH_2", "5": "CH_3", "6": "CH_4"}
    result = server.draw_circuit(str(path), [
        {"lib_id": CONN + "Conn_02x03_Odd_Even", "reference": r, "assignments": nets} for r in ("J1", "J2")])
    assert result["written"], result
    assert result["layout"]["stages"] == [["J1", "J2"]]
    assert result["layout"]["wired_nets"] >= 2
    assert result["legibility"]["totals"]["overlaps"] == 0


def test_a_flag_on_its_own_wire_is_drawn_again(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "f.kicad_sch")
    place(index, path, "R1", (50.8, 50.8), assignments={"1": "A", "2": "GND"})
    added = server.add_symbol_to_schematic(str(path), "power:PWR_FLAG", {"1": "GND"})
    assert added["reference"] == "#FLG001"
    result = server.auto_layout_schematic(str(path), mode="rails", apply=True)
    assert result["applied"], result
    assert result["verification"]["flagged"] == ["GND"]
    assert result["verification"]["legibility"]["totals"]["overlaps"] == 0
    flags = [s for s in sexpr.children(SchematicEditor.load(path).tree, "symbol") if (_reference(s) or "").startswith("#FLG")]
    assert len(flags) == 1


# --- references, checks --------------------------------------------------------


@pytest.mark.parametrize("lib_id, ref", [
    ("power:PWR_FLAG", "#FLG001"), (CONN + "Conn_01x04", "J1"), ("Diode:1N4148W", "D1"), ("Transistor_BJT:BC817", "Q1"),
    ("Isolator:PC817", "U1"), ("Device:Polyfuse", "F1"), ("Device:Buzzer", "BZ1")])
def test_a_new_part_takes_its_librarys_reference(install, index, tmp_path, lib_id, ref):  # noqa: F811
    editor = SchematicEditor.load(blank(install, tmp_path / "r.kicad_sch"))
    assert editor.place_symbol(index, lib_id, {})["reference"] == ref


def test_a_projects_own_symbols_raise_no_warning_in_the_check(install, tmp_path):  # noqa: F811
    server.create_project(str(tmp_path / "p"), "p")
    sheet = tmp_path / "p" / "p.kicad_sch"
    server.create_library_symbol(project_dir=str(tmp_path / "p"), library="own", name="PART", description="x",
                                 pins=[{"number": "1", "name": "A", "type": "passive", "side": "left"}])
    assert server.add_symbol_to_schematic(str(sheet), "own:PART", {"1": "GND"}).get("reference")
    whole = server.run_erc(str(sheet), severity_all=True)
    found = int(re.search(r"Found (\d+) violations", whole["stdout"])[1])
    checked = verify.start(install, verify.Project(sheet), sheet.read_text(encoding="utf-8"))[1].result()
    assert checked == found


# --- the tools -------------------------------------------------------------------


def test_nothing_is_written_when_a_pin_is_unknown(install, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "n.kicad_sch")
    before = path.read_bytes()
    result = server.draw_circuit(str(path), [
        {"lib_id": "Device:R", "assignments": {"1": "A"}}, {"lib_id": "Device:R", "assignments": {"9": "A"}}])
    assert "no pin 9" in result["message"]
    assert path.read_bytes() == before


def test_a_circuit_too_large_for_the_sheet_gets_larger_paper(install, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "big.kicad_sch")
    result = server.draw_circuit(str(path), [
        {"lib_id": CONN + "Conn_01x20", "assignments": {str(p): f"LONG_NAME_{k}_{p}" for p in range(1, 21)},
         "block": f"Connector {k}"} for k in range(8)])
    assert result["written"], result
    assert result["paper"] in ("A3", "A2") and f'(paper "{result["paper"]}")' in path.read_text(encoding="utf-8")
    assert result["legibility"]["totals"]["overlaps"] == 0


def test_parts_drawn_later_join_the_blocks_there(install, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "l.kicad_sch")
    for lib, block in (("Device:R", "One"), ("Device:C", "Two")):
        assert server.draw_circuit(str(path), [
            {"lib_id": lib, "assignments": {"1": "A", "2": "GND"}, "block": block}])["written"]
    result = server.draw_circuit(str(path), [{"lib_id": "Device:R", "assignments": {"1": "A", "2": "B"}, "block": "One"}])
    assert result["layout"]["blocks"] == {"One": ["R1", "R2"], "Two": ["C1"]}


def test_without_layout_the_drawing_stays_as_it_was(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "k.kicad_sch")
    place(index, path, "R1", (50.8, 50.8), assignments={"1": "A"})
    result = server.draw_circuit(str(path), [{"lib_id": "Device:R", "assignments": {"1": "A"}}], layout=False)
    assert result["written"] and "layout" not in result
    assert sexpr.values(_symbol(path, "R1"), "at")[:2] == [50.8, 50.8]


def test_not_fitted_and_fields_shown(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "d.kicad_sch")
    place(index, path, "R1", (50.8, 50.8))
    server.set_symbol_fields(str(path), "R1", {"MPN": "ABC"}, dnp=True, visible={"MPN": True, "Value": False})
    node = _symbol(path, "R1")
    from kicad_mcp.wiring import _hidden
    hidden = {str(p[1]): _hidden(p) for p in sexpr.children(node, "property")}
    assert str(sexpr.value(node, "dnp")) == "yes"
    assert (hidden["MPN"], hidden["Value"]) == (False, True)
    server.set_symbol_fields(str(path), "R1", dnp=False)
    assert str(sexpr.value(_symbol(path, "R1"), "dnp")) == "no"
    assert "error" in server.set_symbol_fields(str(path), "R1", visible={"NONE": True})
    netlist(install, path)  # KiCad still reads it


def test_notes_are_added_clear_of_the_drawing(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "e.kicad_sch")
    place(index, path, "R1", (50.8, 50.8), assignments={"1": "A", "2": "GND"})
    result = server.edit_notes(str(path), add=[{"text": "first\nsecond"}, {"text": "here", "x": 100, "y": 20}])
    assert [n["position"] for n in result["added"]][1] == {"x": 100.0, "y": 20.0}
    assert _review(index, path)["totals"]["overlaps"] == 0
    assert "error" in server.edit_notes(str(path), add=[{"text": "x", "block": "No such"}])


def test_the_title_block_is_filled_in(install, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "b.kicad_sch")
    out = server.set_title_block(str(path), date="2030-01-02", revision="B", comments={"1": "Draft", "2": "x"})
    out = server.set_title_block(str(path), comments={"2": "Checked"})
    assert (out["title"], out["date"], out["rev"]) == ("Tidy", "2030-01-02", "B")
    assert out["comments"] == {"1": "Draft", "2": "Checked"}
    netlist(install, path)
    assert "error" in server.set_title_block(str(path), comments={"12": "x"})


# --- moving and wiring -----------------------------------------------------------


def _two_wired(install, index, path):  # noqa: F811
    blank(install, path)
    a, b = (50.8, 50.8), (76.2, 50.8)
    place(index, path, "R1", a, assignments={"1": "A"})
    place(index, path, "R2", b, assignments={"1": "B"})
    draw(path, pin2(a), (50.8, 63.5), (76.2, 63.5), pin2(b), label="MID", label_at=(58.42, 63.5))
    return path


def test_parts_moved_apart_stay_connected(install, index, tmp_path):  # noqa: F811
    path = _two_wired(install, index, tmp_path / "v.kicad_sch")
    before = _nets(install, path)
    result = server.move_symbols(str(path), [{"reference": "R1", "by": [-5.08, 0]}, {"reference": "R2", "by": [7.62, 2.54]}],
                                 picture=False)
    assert result["written"], result
    assert _nets(install, path) == before


def test_a_part_moved_along_its_own_wire_leaves_no_stub(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "s.kicad_sch")
    for ref, x in (("R1", 50.8), ("R2", 101.6)):
        editor = SchematicEditor.load(path)
        editor.place_symbol(index, "Device:R", {}, reference=ref, at=(x, 50.8), angle=90)
        editor.save()
    draw(path, (54.61, 50.8), (97.79, 50.8), label="MID", label_at=(58.42, 50.8))
    before = _nets(install, path)
    result = server.move_symbols(str(path), [{"reference": "R2", "by": [-5.08, 0]}], picture=False)
    assert result["written"], result
    assert _nets(install, path) == before


def test_a_mirror_can_be_taken_off(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "n.kicad_sch")
    editor = SchematicEditor.load(path)
    editor.place_symbol(index, "Transistor_BJT:BC817", {}, reference="Q1", at=(50.8, 50.8), mirror="y")
    editor.save()
    result = server.move_symbols(str(path), [{"reference": "Q1", "by": [0, 0], "mirror": "none"}], picture=False)
    assert result["written"], result
    assert sexpr.child(_symbol(path, "Q1"), "mirror") is None


def test_nets_are_wired_inside_each_block_only(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "b.kicad_sch")
    for ref, at in (("R1", (50.8, 50.8)), ("R2", (63.5, 50.8)), ("R3", (152.4, 50.8)), ("R4", (165.1, 50.8)),
                    ("R5", (215.9, 50.8))):
        place(index, path, ref, at, assignments={"1": "BUS"})
    editor = SchematicEditor.load(path)
    for title, box in (("One", (30.48, 20.32, 91.44, 76.2)), ("Two", (132.08, 20.32, 185.42, 76.2)),
                       ("Three", (198.12, 20.32, 241.3, 76.2))):
        editor.tree += rails._block_frame(title, box)
    editor._move_trailing_blocks_last()
    editor.save()
    before = _nets(install, path)

    result = server.route_nets(str(path), blocks=True)

    assert result["written"], result
    assert [r["pins"] for r in result["routed"]] == [2, 2]
    assert _nets(install, path) == before
    labels = [lab for lab in sexpr.children(SchematicEditor.load(path).tree, "label") if lab[1] == "BUS"]
    assert len(labels) == 3  # one on each block's wire, and R5's own
    wires = sexpr.children(SchematicEditor.load(path).tree, "wire")
    assert all(max(float(p[1]) for p in sexpr.children(sexpr.child(w, "pts"), "xy")) < 91.44
               or min(float(p[1]) for p in sexpr.children(sexpr.child(w, "pts"), "xy")) > 132.08 for w in wires)


@pytest.mark.parametrize("wired", [True, False])
def test_a_flag_on_a_global_name_is_drawn_again(install, index, tmp_path, wired):  # noqa: F811
    """Alone with its label, and hanging on the wiring of a part."""
    path = blank(install, tmp_path / "g.kicad_sch")
    at = (50.8, 50.8)
    place(index, path, "R1", at)
    editor = SchematicEditor.load(path)
    builder = editor._builder()
    top, flag = pin1(at), (101.6, 76.2)
    if wired:
        flag = (76.2, top[1])
        builder.add_wire(top, flag)
    else:
        builder.add_global_label("HEATER", top)
    builder.add_global_label("HEATER", flag)
    builder.add_power_symbol(index, "power:PWR_FLAG", flag, (0, -1))
    editor._merge(builder)
    editor.save()
    before = _nets(install, path)

    for _ in range(2):  # and again, from the flag it drew
        result = server.auto_layout_schematic(str(path), mode="rails", apply=True)
        assert result["applied"], result
        assert result["verification"]["flagged"] == ["HEATER"]
        assert result["verification"]["legibility"]["totals"]["overlaps"] == 0
        assert _nets(install, path) == before
    tree = SchematicEditor.load(path).tree
    assert len([s for s in sexpr.children(tree, "symbol") if (_reference(s) or "").startswith("#FLG")]) == 1
    assert [str(n[1]) for n in sexpr.children(tree, "global_label")] == ["HEATER"] * 2


def test_rails_is_the_default_layout(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "d.kicad_sch")
    place(index, path, "R1", (50.8, 50.8), assignments={"1": "A", "2": "GND"})
    assert "upright" in server.auto_layout_schematic(str(path))["verification"]


@pytest.mark.parametrize("mode", ["grid", "functional"])
def test_moving_parts_to_a_grid_takes_texts_off_the_wiring(install, index, tmp_path, mode):  # noqa: F811
    path = blank(install, tmp_path / "g.kicad_sch")
    for k, (lib, nets) in enumerate([("Device:R", {"1": "A", "2": "GND"}), ("Device:C", {"1": "VIN", "2": "GND"}),
                                     ("Transistor_BJT:BC817", {"B": "A", "E": "GND", "C": "OUT"})]):
        server.add_symbol_to_schematic(str(path), lib, nets, x=50.8 + 38.1 * k, y=76.2, library_fields=False)
    server.add_symbol_to_schematic(str(path), "power:PWR_FLAG", {"1": "GND"})
    before = _nets(install, path)
    assert _review(index, path)["totals"]["overlaps"] > 2

    result = server.auto_layout_schematic(str(path), mode=mode, apply=True)

    assert result["applied"], result
    assert result["verification"]["legibility"]["totals"]["overlaps"] == 0, result["verification"]["legibility"]
    assert _review(index, path)["totals"]["overlaps"] == 0
    assert _nets(install, path) == before


def test_a_grid_that_cannot_keep_the_wiring_says_what_can(install, index, tmp_path, monkeypatch):  # noqa: F811
    from kicad_mcp.errors import ToolInputError
    path = blank(install, tmp_path / "x.kicad_sch")
    place(index, path, "R1", (50.8, 50.8))

    def refuse(*a, **k):
        raise ToolInputError("In the way.")

    monkeypatch.setattr("kicad_mcp.moves.move_and_verify", refuse)
    result = server.auto_layout_schematic(str(path), mode="grid", apply=True)
    assert result["applied"] is False and "rails" in result["reason"]
