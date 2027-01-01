"""auto_layout_schematic(mode="rails"): supplies up, ground down, signal in line."""

from __future__ import annotations

import pytest

from kicad_mcp import rails, server, sexpr, tidy
from kicad_mcp.editor import SchematicEditor
from kicad_mcp.errors import ToolInputError

from tidy_fixtures import blank, draw, index, install, netlist, pin1, pin2, place  # noqa: F401 - fixtures


@pytest.mark.parametrize("net, way", [
    ("GND", "down"), ("/AGND", "down"), ("/GND?", "down"), ("-12V", "down"),
    ("+3V3", "up"), ("/12V_IN", "up"), ("/8V?", "up"), ("VCC", "up"),
    ("/VBIAS?", "up"), ("VREF_2V5", "up"), ("5V_EN", None), ("12V_SENSE", None), ("VCOMP", None),
    ("/REV_OUT", None), ("/NET_Q101_3?", None), (None, None),
])
def test_what_a_net_is(net, way):
    assert rails.rail(net) == way


def test_pack_keeps_boxes_apart():
    sizes = [(50, 40), (20, 10), (20, 10), (30, 30), (60, 5)]
    at, width, height = rails.pack(sizes, 80, 5)
    boxes = [(x, y, x + w, y + h) for (x, y), (w, h) in zip(at, sizes)]
    assert width <= 80 and height == max(b[3] for b in boxes)
    for k, a in enumerate(boxes):
        for b in boxes[k + 1:]:
            assert a[2] + 5 <= b[0] or b[2] + 5 <= a[0] or a[3] + 5 <= b[1] or b[3] + 5 <= a[1]


pytestmark = pytest.mark.requires_kicad

Q = "Transistor_BJT:BC817"  # 1 base on the left, 3 collector up, 2 emitter down


@pytest.fixture
def switch(install, index, tmp_path):  # noqa: F811
    """A transistor stage placed without sense: R1 to its base, R2 base to ground, R3 its pull-up, C1 decoupling."""
    path = blank(install, tmp_path / "s.kicad_sch")
    place(index, path, "Q1", (101.6, 50.8), Q, {"1": "BASE", "2": "GND", "3": "OUT"})
    place(index, path, "R1", (50.8, 101.6), assignments={"1": "BASE", "2": "DRIVE"})
    place(index, path, "R2", (76.2, 25.4), assignments={"1": "GND", "2": "BASE"})
    place(index, path, "R3", (152.4, 127.0), assignments={"1": "OUT", "2": "+5V"})
    place(index, path, "C1", (177.8, 50.8), "Device:C", assignments={"1": "GND", "2": "+5V"})
    return path


def _pins(install, index, path):  # noqa: F811
    geom = tidy.SheetGeometry.load(SchematicEditor.load(path), index, netlist(install, path))
    return geom.pins, geom


def _connected(install, path):
    return {n["name"]: {(x["reference"], x["pin"]) for x in n["nodes"]} for n in netlist(install, path)["nets"]}


def test_supply_on_top_and_ground_at_the_foot(install, index, switch):  # noqa: F811
    before = _connected(install, switch)

    result = server.auto_layout_schematic(str(switch), mode="rails", apply=True)

    assert result["applied"], result
    assert _connected(install, switch) == before
    pins, _ = _pins(install, index, switch)
    base, out = pins["Q1", "1"][0], pins["Q1", "3"][0]
    # R3 stands above the collector, its supply pin on top; R2 below the base, its ground pin at the foot.
    assert pins["R3", "2"][1] == (0, -1) and pins["R3", "2"][0][1] < pins["R3", "1"][0][1] < out[1]
    assert pins["R2", "1"][1] == (0, 1) and pins["R2", "1"][0][1] > pins["R2", "2"][0][1] > base[1]
    assert pins["C1", "2"][1] == (0, -1) and pins["C1", "1"][1] == (0, 1)
    # R1 carries the signal: lying down, level with the base.
    assert pins["R1", "1"][1] == (1, 0) and pins["R1", "1"][0][1] == base[1]


def test_supply_symbols_point_up_and_ground_symbols_down(install, index, switch):  # noqa: F811
    server.auto_layout_schematic(str(switch), mode="rails", apply=True)

    pins, _ = _pins(install, index, switch)
    upright = {pins[k][0] for k in (("R2", "1"), ("R3", "2"), ("C1", "1"), ("C1", "2"))}
    tree = sexpr.parse(switch.read_text(encoding="utf-8"))
    angles = [float(sexpr.values(s, "at")[2]) for s in sexpr.children(tree, "symbol")
              if tidy._key(sexpr.values(s, "at")) in upright and str(sexpr.value(s, "lib_id")).startswith("power:")]
    assert angles == [0.0] * 4


def test_preview_leaves_the_file_alone(switch):
    before = switch.read_bytes()
    result = server.auto_layout_schematic(str(switch), mode="rails")
    assert not result["applied"] and result["verification"]["verification"].startswith("passed"), result
    assert len(result["moves"]) == 5 and switch.read_bytes() == before


def test_drawn_wiring_without_a_name_is_drawn_again(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "w.kicad_sch")
    a, b = (50.8, 50.8), (76.2, 50.8)
    place(index, path, "R1", a, assignments={"1": "IN"})
    place(index, path, "R2", b, assignments={"1": "OUT"})
    draw(path, pin2(a), (50.8, 63.5), (76.2, 63.5), pin2(b))
    before = _connected(install, path)

    result = server.auto_layout_schematic(str(path), mode="rails", apply=True)

    assert result["applied"], result
    assert _connected(install, path) == before
    pins, geom = _pins(install, index, path)
    assert geom.pieces_at(pins["R1", "2"][0]) == geom.pieces_at(pins["R2", "2"][0]) != set()
    assert rails.TEMP not in path.read_text(encoding="utf-8")


def test_a_ground_bus_becomes_a_symbol_on_each_pin(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "g.kicad_sch")
    a, b = (50.8, 50.8), (76.2, 50.8)
    place(index, path, "R1", a, assignments={"1": "A", "2": "GND"})
    place(index, path, "R2", b, assignments={"1": "B"})
    _, geom = _pins(install, index, path)
    x, y = next(iter(geom.power_points))
    draw(path, (x, y), (x, 76.2), (b[0], 76.2), pin2(b))
    before = _connected(install, path)

    result = server.auto_layout_schematic(str(path), mode="rails", apply=True)

    assert result["applied"], result
    assert _connected(install, path) == before
    _, geom = _pins(install, index, path)
    assert len(geom.power_points) == 2 and not geom.wires


def test_a_frame_follows_its_parts(install, index, switch):  # noqa: F811
    editor = SchematicEditor.load(switch)
    corners = [(20.32, 12.7), (200.66, 12.7), (200.66, 149.86), (20.32, 149.86), (20.32, 12.7)]
    editor.tree.insert(-1, sexpr.make(
        "polyline", sexpr.make("pts", *(sexpr.make("xy", *c) for c in corners)),
        sexpr.make("stroke", sexpr.make("width", 0), sexpr.make("type", sexpr.sym("dash"))),
        sexpr.make("fill", sexpr.make("type", sexpr.sym("none"))),
        sexpr.make("uuid", "0e7398a2-180e-5e13-bc2b-09865b55232a")))
    editor.save()

    result = server.auto_layout_schematic(str(switch), mode="rails", apply=True)

    assert result["applied"], result
    pins, _ = _pins(install, index, switch)
    (_, box), = rails.frames(SchematicEditor.load(switch).tree)
    assert box != (20.32, 12.7, 200.66, 149.86)
    assert all(box[0] < x < box[2] and box[1] < y < box[3] for (x, y), _ in pins.values())


def test_a_part_that_cannot_stand_upright_keeps_its_angle(index):  # noqa: F811
    """When no quarter turn points the pin the way asked for, none is forced."""
    from kicad_mcp.generator import PlacedSymbol
    pins = index.pins("Device:R")
    old = PlacedSymbol("R1", "", "Device:R", x=10.0, y=10.0, angle=90.0, unit=1, uuid="", pins=pins)
    assert rails._turned(old, pins[0], (1, 1)).angle == 90.0


@pytest.mark.parametrize("name, drawn", [
    ("GND", ("power:GND", "GND")), ("5V", ("power:+5V", "+5V")), ("3.3V", ("power:+3V3", "+3V3")),
    ("+12V", ("power:+12V", "+12V")), ("8V?", ("power:+8V", "+8V?")), ("-12V", ("power:-12V", "-12V")),
    ("12V_IN", ("power:+12V", "12V_IN")), ("VBIAS?", ("power:VCC", "VBIAS?")), ("GND_ISO", ("power:GND", "GND_ISO")),
])
def test_the_symbol_of_a_supply(index, name, drawn):  # noqa: F811
    assert rails.power_symbol(index, name) == drawn


def _name_pins(path, index, install, names, kind="label"):  # noqa: F811
    """Put a plain name on pins, as a sheet drawn from a board model has them."""
    pins, _ = _pins(install, index, path)
    editor = SchematicEditor.load(path)
    builder = editor._builder()
    for key, text in names.items():
        (builder.add_label if kind == "label" else builder.add_global_label)(text, pins[key][0])
    editor._merge(builder)
    editor.save()


def _symbols(path):
    out = {}
    for s in sexpr.children(SchematicEditor.load(path).tree, "symbol"):
        lib_id = str(sexpr.value(s, "lib_id"))
        if lib_id.startswith("power:"):
            out.setdefault((lib_id, rails._value(s)), []).append(tidy._key(sexpr.values(s, "at")))
    return out


@pytest.fixture
def named(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "n.kicad_sch")
    place(index, path, "R1", (50.8, 50.8))
    place(index, path, "R2", (76.2, 50.8))
    _name_pins(path, index, install, {("R1", "1"): "5V", ("R1", "2"): "OUT", ("R2", "1"): "OUT", ("R2", "2"): "GND"})
    return path


def test_supplies_are_drawn_as_power_symbols(install, index, named):  # noqa: F811
    result = server.auto_layout_schematic(str(named), mode="rails", apply=True)

    assert result["applied"], result
    assert _connected(install, named) == {
        "+5V": {("R1", "1")}, "GND": {("R2", "2")}, "/OUT": {("R1", "2"), ("R2", "1")}}
    assert "5V" not in {lab.text for lab in _pins(install, index, named)[1].labels}
    drawn = _symbols(named)
    # One on the pin, one under the flag that tells KiCad's rule check the supply is fed.
    assert len(drawn["power:+5V", "+5V"]) == len(drawn["power:GND", "GND"]) == 2
    assert len(drawn["power:PWR_FLAG", "PWR_FLAG"]) == 2


def test_laying_out_again_keeps_one_flag_per_supply(install, index, named):  # noqa: F811
    server.auto_layout_schematic(str(named), mode="rails", apply=True)
    once, nets = _symbols(named), _connected(install, named)
    result = server.auto_layout_schematic(str(named), mode="rails", apply=True)
    assert result["applied"], result
    assert _connected(install, named) == nets
    assert {k: len(v) for k, v in _symbols(named).items()} == {k: len(v) for k, v in once.items()}


def test_a_global_name_is_kept_for_the_other_sheets(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "g.kicad_sch")
    place(index, path, "R1", (50.8, 50.8))
    _name_pins(path, index, install, {("R1", "1"): "5V"}, "global")
    result = server.auto_layout_schematic(str(path), mode="rails", apply=True)
    assert result["applied"], result
    assert ("power:+5V", "5V") in _symbols(path) and "5V" in _connected(install, path)


def test_two_supplies_are_never_joined(install, index, named):  # noqa: F811
    """5V and +5V are two nets here: drawing 5V as +5V would short them."""
    place(index, named, "R3", (101.6, 50.8), assignments={"1": "+5V"})
    before = _connected(install, named)
    result = server.auto_layout_schematic(str(named), mode="rails", apply=True)
    assert result["applied"], result
    after = _connected(install, named)
    assert after["/5V"] == before["/5V"] and after["+5V"] == before["+5V"]


def test_the_router_sees_text_where_it_is(index):  # noqa: F811
    from kicad_mcp import wiring
    from kicad_mcp.generator import PlacedSymbol
    placed = PlacedSymbol("R1", "", "Device:R", x=0.0, y=0.0, angle=0.0, unit=1, uuid="", pins=index.pins("Device:R"))
    text = sexpr.make("property", "Value", "0123456789", sexpr.make("at", 10, 5, 0),
                      sexpr.make("effects", sexpr.make("justify", sexpr.sym("left"))))
    assert wiring.field_box(placed, text) == pytest.approx((10, 3.73, 22, 6.27))
    del text[-1]
    assert wiring.field_box(placed, text) == pytest.approx((4, 3.73, 16, 6.27))


def test_sheets_it_cannot_redraw_are_refused(switch):
    editor = SchematicEditor.load(switch)
    editor.tree.insert(-1, sexpr.make("bus", sexpr.make("pts", sexpr.make("xy", 10, 10), sexpr.make("xy", 20, 10))))
    with pytest.raises(ToolInputError, match="buses"):
        rails.detach(editor, None, tidy.SheetGeometry(), {"nets": []})


def _ground_points(install, path):  # noqa: F811
    """For every ground symbol on the sheet, how far above and below its pin its drawing reaches, in mm."""
    from kicad_mcp.editor import _embedded_definitions, _local_points, _placed_unit

    index = server.symbol_index(str(path.parent))
    tree = SchematicEditor.load(path).tree
    embedded = _embedded_definitions(tree)
    out = []
    for node in sexpr.children(tree, "symbol"):
        if not any(p[1] == "Value" and p[2].rstrip("?") == "GND" for p in sexpr.children(node, "property")):
            continue
        placed = _placed_unit(index, embedded, node)
        at = placed.pin_point(placed.pins[0])
        ys = [placed.to_canvas(x, y)[1] - at[1] for x, y in _local_points(embedded[placed.lib_id], 1, False)]
        out.append((round(-min(ys), 2), round(max(ys), 2)))
    return out


def test_a_ground_drawn_sideways_on_a_model_sheet_does_not_end_up_pointing_up(install, tmp_path):  # noqa: F811
    """The model's sheet draws a ground beside a side pin; turning the part must turn the ground down, not up."""
    from kicad_mcp import board_model
    model = tmp_path / "m.json"
    saved = board_model.update(str(model), {
        "parts": [{"ref": "C1"}, {"ref": "C2"}],
        "pins": [{"ref": "C1", "pin": "2", "net": "GND"}, {"ref": "C2", "pin": "1", "net": "GND"}],
        "connections": [{"a": "C1.1", "b": "C2.2", "source": "continuity"},
                        {"a": "C1.2", "b": "C2.1", "source": "continuity"}]})
    assert saved["saved"], saved
    assert "error" not in server.generate_schematic_from_model(str(model), str(tmp_path / "out"), "m")
    sheet = tmp_path / "out" / "m.kicad_sch"

    result = server.auto_layout_schematic(str(sheet), mode="rails", apply=True)

    assert result["applied"], result
    grounds = _ground_points(install, sheet)
    assert grounds and all(above <= 0 < below for above, below in grounds), grounds


def _frames(path):
    """Each frame's title and the references of the parts inside it, and the frames' boxes."""
    tree = sexpr.parse(path.read_text(encoding="utf-8"))
    boxes = [b for _, b in rails.frames(tree)]

    def inside(at, b):
        return b[0] <= at[0] <= b[2] and b[1] <= at[1] <= b[3]

    out = {}
    for box in boxes:
        title = next(str(t[1]) for t in sexpr.children(tree, "text") if inside([float(v) for v in sexpr.values(t, "at")], box))
        out[title] = {r for s in sexpr.children(tree, "symbol")
                      for p in sexpr.children(s, "property") if p[1] == "Reference" and not (r := str(p[2])).startswith("#")
                      and inside([float(v) for v in sexpr.values(s, "at")], box)}
    return out, boxes


def test_blocks_frame_the_parts_named_for_them(install, switch):  # noqa: F811
    before = _connected(install, switch)

    result = server.auto_layout_schematic(str(switch), mode="rails", apply=True, blocks=[
        {"title": "Switch", "parts": ["Q1", "R?"]}, {"title": "Supply", "parts": ["C*"]}])

    assert result["applied"], result
    assert _connected(install, switch) == before
    held, (a, b) = _frames(switch)
    assert held == {"Switch": {"Q1", "R1", "R2", "R3"}, "Supply": {"C1"}}
    assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]


def test_new_blocks_replace_the_old_frames_and_the_rest_goes_to_other_parts(install, switch):  # noqa: F811
    server.auto_layout_schematic(str(switch), mode="rails", apply=True,
                                 blocks=[{"title": "All", "parts": ["*"]}])

    result = server.auto_layout_schematic(str(switch), mode="rails", apply=True,
                                          blocks=[{"title": "Supply", "parts": ["C1"]}])

    assert result["applied"], result
    assert _frames(switch)[0] == {"Supply": {"C1"}, "Other parts": {"Q1", "R1", "R2", "R3"}}


@pytest.mark.parametrize("blocks, why", [
    ([{"title": "A", "parts": ["Z9"]}], "Z9"),
    ([{"parts": ["C1"]}], "title"),
])
def test_blocks_that_name_nothing_are_refused(switch, blocks, why):
    before = switch.read_bytes()
    result = server.auto_layout_schematic(str(switch), mode="rails", apply=True, blocks=blocks)
    assert why in result["message"], result
    assert switch.read_bytes() == before


def test_stages_never_join_two_frames_so_neither_is_left_empty(install, switch):  # noqa: F811
    """R1 alone in a frame of its own used to move in with the transistor, its frame left behind empty."""
    server.auto_layout_schematic(str(switch), mode="rails", apply=True,
                                 blocks=[{"title": "Input", "parts": ["R1"]}])

    result = server.auto_layout_schematic(str(switch), mode="rails", apply=True)

    assert result["applied"], result
    assert _frames(switch)[0] == {"Input": {"R1"}, "Other parts": {"C1", "Q1", "R2", "R3"}}


def test_a_note_in_a_replaced_frame_stays_by_its_parts_and_a_free_one_under_no_frame(install, switch):  # noqa: F811
    server.auto_layout_schematic(str(switch), mode="rails", apply=True, blocks=[{"title": "All", "parts": ["*"]}])
    (_, box), = rails.frames(SchematicEditor.load(switch).tree)
    editor = SchematicEditor.load(switch)
    builder = editor._builder()
    builder.add_text("the pull-up", (box[0] + 5.08, box[3] - 2.54))
    builder.add_text("about the sheet", (box[0], box[3] + 5.08))
    editor._merge(builder)
    editor.save()

    result = server.auto_layout_schematic(str(switch), mode="rails", apply=True,
                                          blocks=[{"title": "Stage", "parts": ["Q1", "R?"]},
                                                  {"title": "A supply with a long title", "parts": ["C1"]}])

    assert result["applied"], result
    tree = SchematicEditor.load(switch).tree
    at = {str(t[1]): tuple(float(v) for v in sexpr.values(t, "at")[:2]) for t in sexpr.children(tree, "text")}
    boxes = [b for _, b in rails.frames(tree)]
    assert set(at) == {"Stage", "A supply with a long title", "the pull-up", "about the sheet"}
    assert rails._holds(boxes[0], at["the pull-up"])
    assert not any(rails._holds(b, at["about the sheet"]) for b in boxes)
    assert boxes[1][2] - boxes[1][0] >= len("A supply with a long title") * rails.TITLE_CHAR

    once = at, sorted(boxes)  # and laying it out again moves nothing
    result = server.auto_layout_schematic(str(switch), mode="rails", apply=True,
                                          blocks=[{"title": "Stage", "parts": ["Q1", "R?"]},
                                                  {"title": "A supply with a long title", "parts": ["C1"]}])
    assert result["applied"], result
    tree = SchematicEditor.load(switch).tree
    again = {str(x[1]): tuple(float(v) for v in sexpr.values(x, "at")[:2]) for x in sexpr.children(tree, "text")}
    assert (again, sorted(b for _, b in rails.frames(tree))) == once


def test_frames_tile_the_area_in_order_without_overlapping():
    shapes = [[(w, h, ([], None), w)] for w, h in ((60, 80), (30, 40), (30, 40), (90, 100), (50, 50), (50, 50))]
    best = rails.tile(shapes, 250, 200)
    assert best and best.w <= 250 and best.h <= 200
    placed = list(rails._spread(best, (0, 0, best.w, best.h)))
    assert [k for k, _, _ in placed] == list(range(6))
    for k, shape, (x0, y0, x1, y1) in placed:  # each frame at least as large as its block needs
        assert x1 - x0 >= shape[0] - 2.54 and y1 - y0 >= shape[1] - 2.54
    boxes = [b for _, _, b in placed]
    for k, a in enumerate(boxes):
        for b in boxes[k + 1:]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]
    assert rails.tile(shapes, 80, 120) is None


def test_a_crystal_numbered_x1_stays_with_its_capacitors(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "x.kicad_sch")
    place(index, path, "X1", (101.6, 50.8), "Device:Crystal", {"1": "OSC_IN", "2": "OSC_OUT"})
    place(index, path, "C1", (50.8, 101.6), "Device:C", assignments={"1": "OSC_IN", "2": "GND"})
    place(index, path, "C2", (152.4, 25.4), "Device:C", assignments={"1": "OSC_OUT", "2": "GND"})

    result = server.auto_layout_schematic(str(path), mode="rails", apply=True)

    assert result["applied"], result
    assert sorted(result["verification"]["stages"][0]) == ["C1", "C2", "X1"]


def test_neighbouring_pins_on_one_supply_share_a_symbol(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "c.kicad_sch")
    place(index, path, "J1", (101.6, 50.8), "Connector_Generic:Conn_01x04",
          {"1": "GND", "2": "GND", "3": "GND", "4": "SIG"})
    before = _connected(install, path)

    for _ in range(2):  # and again, from the wire it drew
        result = server.auto_layout_schematic(str(path), mode="rails", apply=True)
        assert result["applied"], result
        assert _connected(install, path) == before
        pins, geom = _pins(install, index, path)
        ground, = _symbols(path)["power:GND", "GND"]
        pieces = {frozenset(geom.pieces_at(p)) for p in (ground, *(pins["J1", n][0] for n in "123"))}
        assert len(pieces) == 1 and pieces != {frozenset()}  # one symbol, all three pins wired to it


def test_alike_stages_stand_in_one_column_and_lone_parts_in_a_row(install, index, tmp_path):  # noqa: F811
    path = blank(install, tmp_path / "a.kicad_sch")
    for k in (1, 2, 3):
        y = 30.48 * k
        place(index, path, f"Q{k}", (101.6, y), Q, {"1": f"B{k}", "2": "GND", "3": f"OUT{k}"})
        place(index, path, f"R{k}", (50.8 * k, 127.0), assignments={"1": f"B{k}", "2": f"IN{k}"})
        place(index, path, f"C{k}", (152.4 + 12.7 * k, y), "Device:C", assignments={"1": "GND", "2": "+5V"})

    result = server.auto_layout_schematic(str(path), mode="rails", apply=True,
                                          blocks=[{"title": "Switches", "parts": ["*"]}])

    assert result["applied"], result
    at = {m["reference"]: m["to"] for m in result["moves"]}
    assert len({at[f"Q{k}"][0] for k in (1, 2, 3)}) == 1
    assert at["Q1"][1] < at["Q2"][1] < at["Q3"][1]
    assert len({at[f"C{k}"][1] for k in (1, 2, 3)}) == 1
