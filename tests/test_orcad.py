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


def test_legacy_record_prefix_has_u16_pairs():
    from kicad_mcp.orcad import dsn_legacy as L
    r = L.LReader(bytes([13]) + struct.pack("<h", 2) + struct.pack("<4H", 1, 2, 3, 4) + bytes([39, 0xFF, 0xFF]))
    assert r.record() == (13, [(1, 2), (3, 4)])
    assert r.record() == (39, [])
    assert r.p == len(r.b)


def test_legacy_detection():
    from kicad_mcp.orcad import dsn_legacy as L
    assert L.is_legacy(bytes(64), [bytes(64)])
    assert not L.is_legacy(bytes(64) + dsn.MAGIC, [bytes(64)])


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
