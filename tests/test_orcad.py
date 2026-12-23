"""OrCAD Capture import: transforms, names, footprints, netlist comparison; end to end on a real design.

The end-to-end test needs a Capture .DSN, which cannot ship with the repo:
set KICAD_MCP_ORCAD_DSN to one to run it.
"""

from __future__ import annotations

import json
import os
import struct
from pathlib import Path

import pytest

from kicad_mcp.orcad import dsn
from kicad_mcp.orcad.footprints import map_footprint
from kicad_mcp.orcad.importer import compare
from kicad_mcp.orcad.to_kicad import PLACEMENT, _kicad_canvas, graphic_offset, orc, pin_name, safe_name

B = "\\"


def test_every_orientation_has_a_kicad_placement():
    assert sorted(PLACEMENT) == list(range(8))
    for code, (angle, mirror) in PLACEMENT.items():
        for x, y in ((3, 0), (0, 5), (2, -7)):
            assert _kicad_canvas(angle, mirror, x, -y) == tuple(float(v) for v in orc(code, x, y))


def test_orientation_codes():
    assert orc(0, 1, 2) == (1, 2)
    assert orc(1, 1, 0) == (0, -1)          # a quarter turn counter-clockwise on screen
    assert orc(2, 1, 2) == (-1, -2)
    assert orc(4, 1, 2) == (-1, 2)          # mirrored left-right
    assert orc(6, 1, 2) == (1, -2)


def test_graphic_offset_is_the_origin_of_the_stored_top_left():
    # a 20 x 10 power symbol turned a quarter: its box spans x -10..0, y 0..20 around the origin
    assert graphic_offset(3, 20, 10, 100, 200) == (110, 200)


def test_overbars():
    assert pin_name("PB2/D2/C" + B + "S" + B + "2" + B) == "PB2/D2/~{CS2}"
    assert pin_name("R" + B + "E" + B + "S" + B + "E" + B + "T" + B) == "~{RESET}"
    assert pin_name("P9.4/H" + B + "W" + B + "R" + B + "/I" + B + "O" + B + "W" + B) == "P9.4/~{HWR}/~{IOW}"
    assert pin_name("VCC") == "VCC"


def test_safe_name():
    assert safe_name("74HC14A /SO.Normal") == "74HC14A _SO"
    assert safe_name("R.Normal") == "R"


@pytest.mark.parametrize("orcad,symbol,expect", [
    ("SM/R_0603", "R", "Resistor_SMD:R_0603_1608Metric"),
    ("SM/C_1206", "CAP NP", "Capacitor_SMD:C_1206_3216Metric"),
    ("SM/D_0805_21", "LED", "LED_SMD:LED_0805_2012Metric"),
    ("SM/DO214AC_21", "DIODE", "Diode_SMD:D_SMA"),
    ("SM/SOD80C_21", "DIODE", "Diode_SMD:D_MiniMELF"),
    ("SM/SOT23_123", "BC817", "Package_TO_SOT_SMD:SOT-23"),
    ("SOG.050/8/WG.244/L.200", "LM358", "Package_SO:SOIC-8_3.9x4.9mm_P1.27mm"),
    ("SOG.050/14/WG.244/L.350", "74HC14", "Package_SO:SOIC-14_3.9x8.7mm_P1.27mm"),
    ("SOG.050/16/WG.400/L.415", "L4971D", "Package_SO:SOIC-16W_7.5x10.3mm_P1.27mm"),
    ("QUAD.50M/100/WG16.00", "H8S", "Package_QFP:LQFP-100_14x14mm_P0.5mm"),
    ("CPCYL1/D.650/LS.300/.040", "CAPACITOR POL", "Capacitor_THT:CP_Radial_D17.0mm_P7.50mm"),   # 16.5 mm can
    ("POLCON.100/VH/TM1SQS/W.300/4", "HEADER 4", "Connector_PinHeader_2.54mm:PinHeader_1x04_P2.54mm_Vertical"),
])
def test_footprint_mapping(orcad, symbol, expect):
    if not Path("/usr/share/kicad/footprints/Resistor_SMD.pretty").is_dir():
        pytest.skip("KiCad footprint libraries not installed")
    assert map_footprint(orcad, symbol)[0] == expect


def test_unknown_or_risky_footprints_stay_unmapped():
    assert map_footprint("JUMP_SALD", "CIRCUIT BREAKER") == ("", "")
    assert map_footprint("SM/SOT23_321", "ZXCM209") == ("", "")   # other pad order than KiCad's SOT-23
    assert map_footprint("", "R") == ("", "")


def test_compare_finds_splits_and_extras():
    orcad = {"A": {("R1", "1"), ("R2", "1")}, "B": {("R1", "2"), ("C1", "1")}, "~N1": {("C1", "2")}}
    assert compare(orcad, {"A": {("R1", "1"), ("R2", "1")}, "B": {("R1", "2"), ("C1", "1")}})["mismatches"] == 0
    split = compare(orcad, {"A": {("R1", "1")}, "X": {("R2", "1")}, "B": {("R1", "2"), ("C1", "1")}})
    assert split["mismatches"] == 1 and "split_in_kicad" in split["issues"][0]
    extra = compare(orcad, {"A": {("R1", "1"), ("R2", "1"), ("R9", "1")}, "B": {("R1", "2"), ("C1", "1")}})
    assert extra["issues"][0]["extra_in_kicad"] == ["R9.1"]


def test_record_header_and_strings():
    body = struct.pack("<H", 3) + b"abc\0"
    size = 3 + 4 + 4 + len(body)
    data = bytes([13]) + struct.pack("<I", size) + b"\0" * 4 + bytes([13]) + struct.pack("<h", 0) \
        + dsn.MAGIC + struct.pack("<I", 0) + body
    r = dsn.Reader(data)
    t, end, pairs = r.record()
    assert (t, end, pairs) == (13, len(data), [])
    assert r.text() == "abc"


def test_not_a_design(tmp_path):
    bogus = tmp_path / "x.DSN"
    bogus.write_bytes(b"hello")
    with pytest.raises(Exception, match="not an OrCAD"):
        dsn.read(bogus)


def _ltext(t: str) -> bytes:
    return struct.pack("<H", len(t)) + t.encode() + b"\0"


def test_legacy_primitives_have_fixed_sizes():
    from kicad_mcp.orcad import dsn_legacy as L
    line = bytes([41]) + struct.pack("<4i", 0, 10, 6, 4) + bytes(8)
    rect = bytes([40]) + struct.pack("<4i", 1, 2, 3, 4) + bytes(8) + struct.pack("<I", 0) + bytes(4)
    arc = bytes([42]) + struct.pack("<8i", *range(8)) + bytes(8)
    poly = bytes([44]) + bytes(16) + struct.pack("<H", 2) + struct.pack("<4h", 20, 10, 3, 10)
    text = bytes([46]) + struct.pack("<6i", 1, 2, 3, 4, 5, 6) + struct.pack("<HH", 3, 0) + _ltext("+")
    r = L.LReader(line + rect + arc + poly + text)
    got = [L._prim(r) for _ in range(5)]
    assert r.p == len(r.b)
    assert [g.kind for g in got] == ["line", "rect", "arc", "polygon", "text"]
    assert got[0].points == [(0, 10), (6, 4)]
    assert got[1].fill
    assert got[3].points == [(10, 20), (10, 3)]        # stored y, x
    assert got[4].text == "+"


@pytest.mark.parametrize("counted_in", [0, 8])
def test_a_polygons_length_may_take_in_the_preamble_after_it(counted_in):
    """PK_GIOSTRA_A: the length ran 8 bytes on, and the header and the preamble were drawn as corners."""
    corners = [(20, 10), (10, 17), (10, 3), (20, 10)]
    body = bytes(16) + struct.pack("<H", len(corners)) + b"".join(struct.pack("<hh", y, x) for x, y in corners)
    poly = bytes([44, 44]) + struct.pack("<I", len(body) + counted_in) + bytes(4) + body + dsn.MAGIC + bytes(4)
    line = bytes([41, 41]) + struct.pack("<I", 24) + bytes(4) + struct.pack("<4i", 0, 10, 6, 4) + bytes(8)
    r = dsn.Reader(poly + line)
    got = dsn._prims(r, 2, len(r.b))
    assert [g.kind for g in got] == ["polygon", "line"]
    assert got[0].points == corners and got[0].fill
    assert got[1].points == [(0, 10), (6, 4)]


def test_legacy_bitmap_keeps_its_frame_and_the_records_after_it():
    from kicad_mcp.orcad import dsn_legacy as L
    dib = struct.pack("<I", 40) + bytes(60)
    line = bytes([41]) + struct.pack("<4i", 0, 10, 6, 4) + bytes(8)
    r = L.LReader(bytes([47]) + struct.pack("<8i", 5, 6, 70, 80, 0, 0, 0, 0) + struct.pack("<I", len(dib)) + dib + line)
    got = [L._prim(r), L._prim(r)]
    assert [g.kind for g in got] == ["rect", "line"] and got[0].points == [(5, 6), (70, 80)]
    with pytest.raises(dsn.DsnError, match="bitmap"):
        L._prim(L.LReader(bytes([47]) + bytes(32) + struct.pack("<I", 500) + bytes(8)))


def test_legacy_record_prefix_has_u16_pairs():
    from kicad_mcp.orcad import dsn_legacy as L
    r = L.LReader(bytes([13]) + struct.pack("<h", 2) + struct.pack("<4H", 1, 2, 3, 4) + bytes([39, 0xFF, 0xFF]))
    assert r.record() == (13, [(1, 2), (3, 4)])
    assert r.record() == (39, [])
    assert r.p == len(r.b)


def test_legacy_detection():
    from kicad_mcp.orcad import dsn_legacy as L
    assert L.is_legacy(bytes(64))
    assert not L.is_legacy(bytes(64) + dsn.MAGIC)


def _legacy_page(buses: bytes = struct.pack("<H", 0), wires: bytes = struct.pack("<H", 0),
                 parts: bytes = struct.pack("<H", 0)) -> bytes:
    """A page of the old layout with nothing on it but the given buses and wires."""
    none = struct.pack("<H", 0)
    settings = bytearray(156)
    struct.pack_into("<II", settings, 24, 11000, 8500)
    nets = struct.pack("<H", 1) + _ltext("D0") + struct.pack("<I", 7)
    # title blocks, symbols | buses | nets | wires | parts, ports, globals, off-page, ERC, entries, graphics
    return (bytes([dsn.PAGE, 0, 0]) + _ltext("P1") + _ltext("A") + bytes(settings) + none + none + buses + nets
            + wires + parts + none * 6)


def _legacy_wire(kind: int, wid: int, net: int, *ends: int) -> bytes:
    return (bytes([kind, 0, 0]) + struct.pack("<3I", wid, net, 0) + struct.pack("<4i", *ends) + b"\0"
            + struct.pack("<HH", 0, 0))


def test_legacy_page_with_a_bus():
    """Each bus lists its member nets by id; the wires after it used to be read two bytes off."""
    from kicad_mcp.orcad import dsn_legacy as L
    buses = struct.pack("<H", 1) + struct.pack("<I", 3) + _ltext("D[0..1]") + struct.pack("<H", 2) \
        + struct.pack("<2I", 7, 8)
    wires = struct.pack("<H", 2) + _legacy_wire(dsn.WIRE_BUS, 1, 3, 0, 0, 0, 50) \
        + _legacy_wire(dsn.WIRE_SCALAR, 2, 7, 10, 10, 40, 10)
    page = L.page(_legacy_page(buses, wires), [], [])
    assert [(w.id, w.net, w.bus) for w in page.wires] == [(1, 3, True), (2, 7, False)]
    assert page.nets == {7: ["D0"]}


def test_legacy_pin_marked_no_connect_keeps_its_number():
    """Capture stores the pin's index negated when it carries a no-connect mark."""
    from kicad_mcp.orcad import dsn_legacy as L
    pins = b"".join(bytes([L.PIN_INSTANCE, 0, 0]) + struct.pack("<3hIIH", k, x, 0, 0, 0, 0)
                    for k, x in ((1, 10), (-4, 20)))
    part = (bytes([L.PLACED_INSTANCE, 0, 0]) + struct.pack("<HHI", 0, 0, 0) + _ltext("LM324") + struct.pack("<I", 9)
            + bytes(8) + struct.pack("<2h", 100, 100) + bytes(4) + struct.pack("<H", 0) + b"\0" + _ltext("U1")
            + struct.pack("<I", 0) + bytes(4) + struct.pack("<H", 2) + pins + _ltext("LM324") + struct.pack("<H", 0))
    page = L.page(_legacy_page(parts=struct.pack("<H", 1) + part), ["LM324"], [])
    assert [q[0] for q in page.instances[0].pins] == [1, 4]


def test_legacy_cache_keeps_the_package_after_the_last_part_cell():
    from kicad_mcp.orcad import dsn_legacy as L
    lib = "C:" + B + "LIB" + B + "GATE.OLB"

    def entry(name: str, kind: int, body: bytes) -> bytes:
        return _ltext(name) + struct.pack("<H", 1) + _ltext(lib) + bytes(8) + struct.pack("<H", kind) + body

    cell = bytes([L.PART_CELL, 0xFF, 0xFF]) + _ltext("74HC14") + _ltext(lib) + struct.pack("<H", 1) \
        + _ltext("74HC14.Normal")
    pins = struct.pack("<H", 2) + _ltext("1") + b"\x7f" + _ltext("2") + b"\x7f"
    package = bytes([dsn.PACKAGE, 0, 0]) + _ltext("74HC14") + _ltext(lib) + _ltext("U") + _ltext("") \
        + _ltext("SO14") + struct.pack("<H", 1) + bytes([dsn.DEVICE, 0xFF, 0xFF]) + _ltext("A") + _ltext("74HC14") + pins
    data = bytes(4) + entry("74HC14", L.PART_CELL, cell) + struct.pack("<H", 1) + entry("74HC14", dsn.PACKAGE, package)
    warnings: list = []
    _, packages, _ = L.cache(data + bytes(8), [], warnings)
    assert warnings == []
    assert packages[("74HC14", lib)].devices[0].pins == ["1", "2"]


def test_resync_is_not_fooled_by_the_end_of_a_skipped_entry():
    """The last bytes of a title block, then a count of one, read like a one-letter entry before the real one."""
    from kicad_mcp.orcad import dsn_legacy as L
    entry = _ltext("VCC_CIRCLE") + struct.pack("<H", 1) + _ltext("C:" + B + "CAPSYM.OLB") + bytes(8) \
        + struct.pack("<H", 0x21) + bytes([0x21, 0, 0])
    tail = b"^\x01F\x00\x01\x000\x00\x01\x00"
    data = bytes(20) + tail + entry + bytes(20)
    assert L._next_entry(L.LReader(data, 0, 2), 4) == 20 + len(tail)


# --- designs built by hand ------------------------------------------------------------


def _part(name: str, *pins: str, bbox=(0, 0, 20, 20)) -> dsn.LibPart:
    return dsn.LibPart(name, "L", [], [dsn.Pin(n, (0, 10 * i), (0, 10 * i), 0, "passive", i + 1)
                                       for i, n in enumerate(pins)], bbox)


def _page(name: str = "P", **kw) -> dsn.Page:
    empty = dict(nets={}, wires=[], instances=[], ports=[], globals=[], offpage=[], no_connects=[],
                 bus_entries=[], graphics=[], title_blocks=[])
    return dsn.Page(name, 11000, 8500, **{**empty, **kw})


def _inst(ref: str, symbol: str, *pins: tuple[int, int, int], x=0, y=0) -> dsn.Instance:
    return dsn.Instance(ref, "", symbol, "L", "", x, y, 0, {}, [],
                        [(i + 1, px, py, wire) for i, (px, py, wire) in enumerate(pins)])


def _wire(wid: int, net: int, x1, y1, x2, y2, *names: str, bus=False) -> dsn.Wire:
    return dsn.Wire(wid, net, x1, y1, x2, y2, bus, [(n, x1, y1, 0) for n in names])


def _design(pages, *parts) -> dsn.Design:
    return dsn.Design(Path("t.dsn"), "MAIN", [], pages, {(p.name, p.library): p for p in parts}, {}, {}, [])


def test_parts_without_pin_numbers():
    """Names that look like pads are the pads; words give way to the order of the pins; a board settles it."""
    d = _design([], _part("OPTO", "1", "2", "4", "6"), _part("TRIAC", "ANODE2", "ANODE1", "GATE"))
    assert [d.pin_number("OPTO", "L", "", 1, i) for i in (1, 3, 4)] == ["1", "4", "6"]
    assert [d.pin_number("TRIAC", "L", "", 1, i) for i in (1, 2, 3)] == ["1", "2", "3"]
    d.by_index[("TRIAC", "L", "")] = False
    assert d.pin_number("TRIAC", "L", "", 1, 3) == "GATE"


def _hierarchical() -> dsn.Design:
    """RES and a bus D[0..1] go into a block; both sides have a net called LOCAL of their own."""
    r = _part("R", "1")
    box = _part("BOX", "RES", "D[0..1]", bbox=(0, 0, 100, 100))
    child = _page("C", scope="CHILD", nets={1: ["RES"], 2: ["D0"], 3: ["LOCAL"], 4: ["D[0..1]"]},
                  wires=[_wire(1, 1, 0, 0, 50, 0, "RES"), _wire(2, 2, 0, 20, 50, 20, "D0"),
                         _wire(3, 3, 0, 40, 50, 40, "LOCAL"), _wire(4, 4, 90, 0, 90, 60, "D[0..1]", bus=True)],
                  instances=[_inst("R11", "R", (50, 0, 1)), _inst("R12", "R", (50, 20, 2)),
                             _inst("R13", "R", (50, 40, 3))])
    block = dsn.Block("SUB", "CHILD", 200, 0, 0, {}, box, [(1, 200, 0, 1), (2, 200, 10, 4)], child)
    main = _page("M", nets={1: ["RESET"], 2: ["AD0"], 3: ["LOCAL"], 4: ["AD[0..1]"]},
                 wires=[_wire(1, 1, 100, 0, 200, 0, "RESET"), _wire(2, 2, 0, 20, 50, 20, "AD0"),
                        _wire(3, 3, 0, 40, 50, 40, "LOCAL"), _wire(4, 4, 150, 10, 200, 10, "AD[0..1]", bus=True)],
                 instances=[_inst("R1", "R", (100, 0, 1)), _inst("R2", "R", (50, 20, 2)), _inst("R3", "R", (50, 40, 3))],
                 blocks=[block])
    return _design([main, child], r)


def test_block_pins_join_the_child_and_names_stay_local():
    from kicad_mcp.orcad.importer import orcad_netlist
    nets = {frozenset(ref for ref, _ in pins) for pins in orcad_netlist(_hierarchical()).values()}
    assert nets == {frozenset({"R1", "R11"}), frozenset({"R2", "R12"}), frozenset({"R3"}), frozenset({"R13"})}


def test_block_becomes_a_sheet_with_its_pins():
    from kicad_mcp import sexpr
    from kicad_mcp.orcad.to_kicad import SheetWriter, SymbolLibrary
    d = _hierarchical()
    w = SheetWriter(d, SymbolLibrary(d, "t"), "t", "root", 20250114, set(), {})
    doc = w.page_doc(d.pages[0], 0, "/root/m", {id(d.pages[1]): ("C.kicad_sch", "sub", "3")})
    sheet = list(sexpr.children(doc, "sheet"))[0]
    assert [p[1] for p in sexpr.children(sheet, "pin")] == ["RES", "D[0..1]"]
    assert "C.kicad_sch" in sexpr.dumps(sheet)


def _drawn(page: dsn.Page):
    from kicad_mcp.orcad.to_kicad import SheetWriter, SymbolLibrary
    d = _design([page], _part("R", "1"))
    return SheetWriter(d, SymbolLibrary(d, "t"), "t", "root", 20250114, set(), {}).page_doc(page, 0, "/root/m")


def test_wire_passing_over_a_bus_corner_is_no_junction():
    from kicad_mcp import sexpr
    page = _page(wires=[_wire(1, 1, 50, 0, 50, 50, bus=True), _wire(2, 1, 50, 50, 50, 90, bus=True),
                        _wire(3, 2, 0, 50, 100, 50)])
    assert list(sexpr.children(_drawn(page), "junction")) == []
    page.wires.append(_wire(4, 2, 20, 50, 20, 90))      # a real branch of the same net
    assert len(list(sexpr.children(_drawn(page), "junction"))) == 1


def _label_spots(page: dsn.Page) -> dict[str, tuple]:
    """Label name -> (x, y in Capture units, angle)."""
    from kicad_mcp import sexpr
    out = {}
    for n in sexpr.children(_drawn(page), "label"):
        at = next(sexpr.children(n, "at"))
        out[n[1]] = (round(at[1] / 0.254) - 50, round(at[2] / 0.254) - 50, at[3])     # the page margin
    return out


def _named(wid: int, net: int, ends: tuple, name: str, at: tuple) -> dsn.Wire:
    return dsn.Wire(wid, net, *ends, False, [(name, *at, 0)])


def test_a_name_in_the_middle_of_a_stub_goes_to_its_open_end():
    """KiCad calls a wire end unconnected unless the label is right on it; Capture names the wire anywhere."""
    page = _page(instances=[_inst("R1", "R", (0, 0, 1)), _inst("R2", "R", (100, 50, 2)), _inst("R3", "R", (0, 100, 3))],
                 wires=[_named(1, 1, (0, 0, 40, 0), "RIGHT", (20, 0)), _named(2, 2, (60, 50, 100, 50), "LEFT", (80, 50)),
                        _named(3, 3, (0, 100, 0, 140), "DOWN", (0, 120))])
    # the text runs back over the wire, where Capture had it
    assert _label_spots(page) == {"RIGHT": (40, 0, 180), "LEFT": (60, 50, 0), "DOWN": (0, 140, 90)}


def test_a_name_stays_put_on_a_wire_without_an_open_end():
    """Joined at both ends; or its end lies on another net's wire, which a label there would join."""
    page = _page(instances=[_inst("R1", "R", (0, 0, 1)), _inst("R2", "R", (40, 0, 1)), _inst("R3", "R", (0, 50, 2))],
                 wires=[_named(1, 1, (0, 0, 40, 0), "JOINED", (20, 0)), _named(2, 2, (0, 50, 40, 50), "TOUCHING", (20, 50)),
                        _wire(3, 3, 40, 30, 40, 90)])
    spots = _label_spots(page)
    assert spots["JOINED"][:2] == (20, 0) and spots["TOUCHING"][:2] == (20, 50)


def test_a_name_on_a_crossing_moves_off_the_other_net():
    """In KiCad a label on two crossing wires names both."""
    page = _page(instances=[_inst("R1", "R", (0, 0, 1)), _inst("R2", "R", (40, 0, 1))],
                 wires=[_named(1, 1, (0, 0, 40, 0), "MINE", (20, 0)), _wire(2, 2, 20, -30, 20, 30)])
    x, y, _angle = _label_spots(page)["MINE"]
    assert y == 0 and 0 <= x <= 40 and x != 20


def test_a_datasheet_property_fills_kicads_own_field():
    from kicad_mcp import sexpr
    inst = _inst("R1", "R", (0, 0, 1))
    inst.props["Datasheet"] = "http://example.com/r.pdf"
    symbol = next(sexpr.children(_drawn(_page(instances=[inst])), "symbol"))
    assert [p[2] for p in sexpr.children(symbol, "property") if p[1] == "Datasheet"] == ["http://example.com/r.pdf"]


def test_a_block_finds_the_schematic_whose_name_holds_a_slash():
    child = _page("P")
    block = dsn.Block("IO", "POWER I/O", 0, 0, 0, {}, _part("BOX", "A"), [])
    pages, unread = [_page("M", blocks=[block])], []
    dsn._attach_blocks(pages, {dsn._stream_name("POWER I\x02O"): ["s"]}, lambda view: [child], unread, [])
    assert block.child is child and not unread


def test_bus_with_two_ranges_keeps_the_widest_label():
    from kicad_mcp import sexpr
    page = _page(wires=[_wire(1, 1, 0, 0, 50, 0, "AB[0..15]", bus=True), _wire(2, 1, 50, 0, 90, 0, "AB[8..15]", bus=True)])
    doc = _drawn(page)
    assert [n[1] for n in sexpr.children(doc, "label")] == ["AB[0..15]"]
    assert [n[1] for n in sexpr.children(doc, "text")] == ["AB[8..15]"]


def test_the_schematic_a_board_was_made_from(monkeypatch):
    from types import SimpleNamespace as NS
    from kicad_mcp.orcad import importer
    main, other = _design([_page(instances=[_inst("R1", "R"), _inst("R9", "R")])]), \
        _design([_page(instances=[_inst("C1", "R"), _inst("C2", "R")])])
    main.schematics = {"MAIN": ["P"], "SUB": ["P"]}
    other.schematic = "SUB"
    monkeypatch.setattr(importer.dsn, "read", lambda path, view=None: other)
    board = NS(components=[NS(reference="C1", value=""), NS(reference="C2", value="")])
    assert importer.schematic_for_board(main, board) is other
    board.components = [NS(reference="R1", value=""), NS(reference="R9", value="")]
    assert importer.schematic_for_board(main, board) is main


def test_page_files_never_share_a_name():
    from kicad_mcp.orcad.importer import _page_files
    d = _design([_page("PAGE1"), _page("page1"), _page("PAGE1", scope="SUB"), _page("top")])
    assert _page_files(d, "TOP") == ["PAGE1.kicad_sch", "page1_2.kicad_sch", "SUB_PAGE1.kicad_sch", "top_2.kicad_sch"]


DSN = os.environ.get("KICAD_MCP_ORCAD_DSN")


@pytest.mark.requires_kicad
@pytest.mark.skipif(not DSN, reason="set KICAD_MCP_ORCAD_DSN to a Capture .DSN")
def test_import_real_design(tmp_path):
    from kicad_mcp.discovery import find_install
    from kicad_mcp.orcad import importer
    report = importer.convert(find_install(), DSN, tmp_path / "out", overwrite=True, board=False)
    assert report["aligned"], json.dumps(report["netlist_check"], indent=1)[:2000]
    assert report["components"] > 0
    assert (tmp_path / "out" / "import_report.json").is_file()


def test_one_net_spelled_in_two_cases():
    from kicad_mcp.orcad.importer import _unify_case
    glob = dsn.Graphic(dsn.GLOBAL, "VCC", "+5v", 0, 0, 20, 10)
    page = _page(wires=[_wire(1, 1, 0, 0, 50, 0, "+5V"), _wire(2, 1, 0, 9, 50, 9, "+5V", "Clk")], globals=[glob])
    _unify_case(_design([page]))
    assert glob.name == "+5V" and page.wires[1].aliases[1][0] == "Clk"


def test_three_copper_layers_become_four():
    from types import SimpleNamespace as NS
    from kicad_mcp.orcad.board import BoardWriter
    inner = NS(vertices=[NS(layer="INNER1", width=8)])
    writer = NS(L=NS(tracks=[inner], obstacles=[], planes={}))
    assert sorted(BoardWriter._copper_layers(writer).values()) == ["B.Cu", "F.Cu", "In1.Cu", "In2.Cu"]


def test_parts_sharing_a_designator_do_not_join_their_nets():
    from kicad_mcp.orcad.importer import compare, orcad_netlist
    page = _page(nets={1: ["A"], 2: ["B"]}, wires=[_wire(1, 1, 0, 0, 50, 0, "A"), _wire(2, 2, 0, 20, 50, 20, "B")],
                 instances=[_inst("R?", "R", (50, 0, 1)), _inst("U1", "R", (0, 0, 1)),
                            _inst("R?", "R", (50, 20, 2)), _inst("U2", "R", (0, 20, 2))])
    nets = orcad_netlist(_design([page], _part("R", "1")))
    good = {"A": {("R?", "1"), ("U1", "1")}, "B": {("R?", "1"), ("U2", "1")}}
    assert compare(nets, good)["mismatches"] == 0 and compare(nets, good)["matched"] == 2
    assert compare(nets, {"A": {("R?", "1"), ("U1", "1"), ("U2", "1")}, "B": {("R?", "1")}})["mismatches"]


def test_a_supply_on_a_net_with_another_name_joins_both():
    from kicad_mcp.orcad.importer import orcad_netlist
    glob = dsn.Graphic(dsn.GLOBAL, "GND_POWER", "GND", 40, 20, 20, 10)
    d = _design([_page("P1", nets={1: ["VSS"]}, wires=[_wire(1, 1, 0, 20, 90, 20)], globals=[glob],
                       instances=[_inst("R1", "R", (0, 20, 1))]),
                 _page("P2", nets={2: ["GND"]}, wires=[_wire(2, 2, 0, 0, 50, 0)], instances=[_inst("R2", "R", (0, 0, 2))]),
                 _page("P3", nets={3: ["VSS"]}, wires=[_wire(3, 3, 0, 0, 50, 0)], instances=[_inst("R3", "R", (0, 0, 3))])],
                _part("R", "1"))
    pin = dsn.Pin("GND", (10, 0), (10, 0), 129, "power_in", 1)
    d.symbols["GND_POWER"] = dsn.Graphic(33, "GND_POWER", "GND_POWER", 0, 0, 20, 10, props={"pins": [pin]})
    assert {("R1", "1"), ("R2", "1"), ("R3", "1")} in orcad_netlist(d).values()
