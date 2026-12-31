"""import_eagle on an Eagle 9 project written here: a schematic of two sheets and its board, kept as one KiCad project.

R1 is turned and mirrored, R2 is on the bottom, IC1 has two gates on two sheets, LED has no number in its name, and FID1
is on the board only.
"""
import json
import math

import pytest

from kicad_mcp.altium import board as bd
from kicad_mcp.discovery import find_install
from kicad_mcp.eagle import importer, xml
from kicad_mcp.errors import ToolInputError

HEAD = '<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE eagle SYSTEM "eagle.dtd">\n<eagle version="9.6.2"><drawing>'
LAYERS = "<layers>" + "".join(f'<layer number="{n}" name="{name}" color="4" fill="1" visible="yes" active="yes"/>' for n, name in (
    (1, "Top"), (16, "Bottom"), (17, "Pads"), (18, "Vias"), (20, "Dimension"), (21, "tPlace"), (22, "bPlace"), (25, "tNames"),
    (26, "bNames"), (27, "tValues"), (28, "bValues"), (91, "Nets"), (94, "Symbols"), (95, "Names"), (96, "Values"))) + "</layers>"
PACKAGES = '''<packages>
<package name="R0603"><smd name="1" x="-0.8" y="0" dx="0.8" dy="0.9" layer="1"/><smd name="2" x="0.8" y="0" dx="0.8" dy="0.9" layer="1"/>
<text x="0" y="1" size="1" layer="25">&gt;NAME</text></package>
<package name="SO6"><smd name="1" x="-2" y="2" dx="1" dy="0.5" layer="1"/><smd name="2" x="-2" y="0" dx="1" dy="0.5" layer="1"/>
<smd name="3" x="-2" y="-2" dx="1" dy="0.5" layer="1"/><smd name="4" x="2" y="-2" dx="1" dy="0.5" layer="1"/>
<smd name="5" x="2" y="0" dx="1" dy="0.5" layer="1"/><smd name="6" x="2" y="2" dx="1" dy="0.5" layer="1"/></package>
<package name="FID"><circle x="0" y="0" radius="0.5" width="0.1" layer="21"/></package></packages>'''


def device(name, prefix, symbol, package, connects, gates=("G$1",)):
    joined = "".join(f'<connect gate="{g}" pin="{p}" pad="{pads}"/>' for g, p, pads in connects)
    return (f'<deviceset name="{name}" prefix="{prefix}"><gates>'
            + "".join(f'<gate name="{g}" symbol="{symbol}" x="0" y="0"/>' for g in gates)
            + f'</gates><devices><device name=""{f" package={chr(34)}{package}{chr(34)}" if package else ""}>'
            f'<connects>{joined}</connects><technologies><technology name=""/></technologies></device></devices></deviceset>')


LIBRARY = f'''<libraries><library name="lib">{PACKAGES}<symbols>
<symbol name="R"><wire x1="-2.54" y1="0.9" x2="2.54" y2="0.9" width="0.25" layer="94"/><wire x1="2.54" y1="0.9" x2="-2.54" y2="0.9" width="0.25" layer="94" curve="-90"/>
<text x="-3.81" y="1.5" size="1.778" layer="95">&gt;NAME</text><text x="-3.81" y="-3.3" size="1.778" layer="96">&gt;VALUE</text>
<pin name="1" x="-5.08" y="0" visible="off" length="short" direction="pas"/><pin name="2" x="5.08" y="0" visible="off" length="short" direction="pas" rot="R180"/></symbol>
<symbol name="AMP"><rectangle x1="-2.54" y1="-2.54" x2="2.54" y2="2.54" layer="94"/><pin name="IN" x="-7.62" y="0" length="middle" direction="in"/>
<pin name="OUT" x="7.62" y="0" length="middle" direction="out" rot="R180"/></symbol>
<symbol name="GND"><wire x1="-1.9" y1="0" x2="1.9" y2="0" width="0.25" layer="94"/><text x="-2.54" y="-2.54" size="1.778" layer="96">&gt;VALUE</text>
<pin name="GND" x="0" y="2.54" visible="off" length="short" direction="sup" rot="R270"/></symbol></symbols><devicesets>
{device("R", "R", "R", "R0603", (("G$1", "1", "1"), ("G$1", "2", "2")))}
{device("DUAL", "IC", "AMP", "SO6", (("A", "IN", "1 2"), ("A", "OUT", "3"), ("B", "IN", "4"), ("B", "OUT", "5")), ("A", "B"))}
{device("GND", "", "GND", "", ())}</devicesets></library></libraries>'''


def net(name, *segments):
    return f'<net name="{name}" class="0">' + "".join(f"<segment>{s}</segment>" for s in segments) + "</net>"


def pins(*names):
    return "".join('<pinref part="{}" gate="{}" pin="{}"/>'.format(*n.split(".")) for n in names)


def wire(x1, y1, x2, y2):
    return f'<wire x1="{x1}" y1="{y1}" x2="{x2}" y2="{y2}" width="0.1524" layer="91"/>'


# R1 is MR90 at (25.4, 25.4): turned, then mirrored, its pin 1 is below (y 20.32) and pin 2 above (y 30.48)
SCHEMATIC = HEAD + LAYERS + f'''<schematic>{LIBRARY}<attributes/><variantdefs/><classes/><parts>
<part name="R1" library="lib" deviceset="R" device="" value="10k"/><part name="R2" library="lib" deviceset="R" device="" value="1k"/>
<part name="LED" library="lib" deviceset="R" device="" value="red"/><part name="IC1" library="lib" deviceset="DUAL" device=""/>
<part name="GND1" library="lib" deviceset="GND" device=""/></parts><sheets>
<sheet><plain><text x="2.54" y="60.96" size="2.54" layer="91" align="center">A note</text></plain><instances>
<instance part="R1" gate="G$1" x="25.4" y="25.4" rot="MR90"/><instance part="R2" gate="G$1" x="50.8" y="30.48"/>
<instance part="IC1" gate="A" x="76.2" y="30.48"/><instance part="GND1" gate="G$1" x="25.4" y="15.24"/></instances><busses/><nets>
{net("SIG", pins("R1.G$1.2", "R2.G$1.1") + wire(25.4, 30.48, 45.72, 30.48))}
{net("N$1", pins("R2.G$1.2", "IC1.A.IN") + wire(55.88, 30.48, 68.58, 30.48))}
{net("GND", pins("R1.G$1.1", "GND1.G$1.GND") + wire(25.4, 20.32, 25.4, 17.78))}
{net("MID", pins("IC1.A.OUT") + wire(83.82, 30.48, 91.44, 30.48) + '<label x="86.36" y="30.48" size="1.778" layer="95"/>')}
</nets></sheet><sheet><plain/><instances><instance part="IC1" gate="B" x="50.8" y="25.4"/>
<instance part="LED" gate="G$1" x="76.2" y="25.4"/></instances><busses/><nets>
{net("MID", pins("IC1.B.IN") + wire(43.18, 25.4, 35.56, 25.4) + '<label x="35.56" y="25.4" size="1.778" layer="95"/>')}
{net("OUT", pins("IC1.B.OUT", "LED.G$1.1") + wire(58.42, 25.4, 71.12, 25.4))}
</nets></sheet></sheets></schematic></drawing></eagle>'''


def signal(name, *contacts, extra=""):
    return f'<signal name="{name}">' + "".join('<contactref element="{}" pad="{}"/>'.format(*c.split(".")) for c in contacts) + extra + "</signal>"


def element(name, package, value, x, y, rot="R0"):
    return f'<element name="{name}" library="lib" package="{package}" value="{value}" x="{x}" y="{y}" rot="{rot}"/>'


BOARD = HEAD + LAYERS + '''<board><plain>''' + "".join(
    f'<wire x1="{a}" y1="{b}" x2="{c}" y2="{d}" width="0.1" layer="20"/>' for a, b, c, d in
    ((0, 0, 40, 0), (40, 0, 40, 20), (40, 20, 0, 20), (0, 20, 0, 0))) + f'''</plain><libraries><library name="lib">{PACKAGES}</library></libraries>
<attributes/><variantdefs/><classes><class number="0" name="default" width="0" drill="0"/></classes>
<designrules name="default"><param name="layerSetup" value="(1*16)"/></designrules><autorouter/><elements>
{element("R1", "R0603", "10k", 5, 5)}{element("R2", "R0603", "1k", 15, 5, "MR90")}{element("LED", "R0603", "red", 35, 5, "R90")}
{element("IC1", "SO6", "DUAL", 25, 10)}{element("FID1", "FID", "", 2, 18)}</elements><signals>
{signal("SIG", "R1.2", "R2.1", extra='<wire x1="5.8" y1="5" x2="9" y2="5" width="0.25" layer="1"/>')}{signal("N$1", "R2.2", "IC1.1", "IC1.2")}
{signal("GND", "R1.1")}{signal("MID", "IC1.3", "IC1.4")}{signal("OUT", "IC1.5", "LED.1")}</signals></board></drawing></eagle>'''


@pytest.fixture(scope="module")
def install():
    try:
        return find_install()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"KiCad not installed: {exc}")


def saved(folder, schematic=SCHEMATIC, board=BOARD):
    folder.mkdir(exist_ok=True)
    (folder / "amp.sch").write_text(schematic, encoding="utf-8")
    if board:
        (folder / "amp.brd").write_text(board, encoding="utf-8")
    return folder / "amp.sch"


def test_the_nets_are_the_pads_eagle_joins(tmp_path):
    design = xml.read(saved(tmp_path))
    _, nets = importer.to_circuits(design)
    assert design.version == "9.6.2" and not design.warnings
    assert nets == {"SIG": {("R1", "2"), ("R2", "1")}, "N$1": {("R2", "2"), ("IC1", "1"), ("IC1", "2")}, "GND": {("R1", "1")},
                    "MID": {("IC1", "3"), ("IC1", "4")}, "OUT": {("IC1", "5"), ("LED1", "1")}}
    assert {p.name: p.value for p in design.parts} == {"R1": "10k", "R2": "1k", "LED": "red", "IC1": "DUAL", "GND1": ""}


@pytest.mark.parametrize("low, high", ((1, 2), (2, 1)))
def test_the_wires_tell_how_a_mirrored_part_stands(tmp_path, low, high):
    text = SCHEMATIC
    if low == 2:                           # the same drawing with the pins the other way round
        text = text.replace('part="R1" gate="G$1" pin="2"', "@").replace('part="R1" gate="G$1" pin="1"', 'part="R1" gate="G$1" pin="2"')
        text = text.replace("@", 'part="R1" gate="G$1" pin="1"')
    design = xml.read(saved(tmp_path, text))
    r1 = design.parts[0]
    place = importer._Place(r1.instances[0].at, r1.instances[0].angle, True, 0, 0)
    ys = [-place(q.at)[1] for q in design.libraries[0].symbols[0].pins]
    assert ys[low - 1] < ys[high - 1]


def test_an_arc_bulges_the_way_its_angle_says():
    half = xml._curve((1, 0), (-1, 0), 180)
    assert max(y for _, y in half) == pytest.approx(1) and all(math.hypot(*p) == pytest.approx(1, abs=1e-3) for p in half)
    assert min(y for _, y in xml._curve((1, 0), (-1, 0), -180)) == pytest.approx(-1)
    assert all(math.hypot(*p) == pytest.approx(1, abs=1e-3) for p in xml._curve((1, 0), (0, -1), 270))


@pytest.mark.parametrize("text, said", ((SCHEMATIC[:900], "damaged"), (BOARD, "no schematic"),
                                        (SCHEMATIC.replace('part="R2" gate="G$1" pin="2"', 'part="R9" gate="G$1" pin="2"'), "R9"),
                                        (SCHEMATIC.replace("<busses/>", '<moduleinsts><moduleinst name="M1"/></moduleinsts><busses/>'), "modules")))
def test_what_cannot_be_read_is_said(tmp_path, text, said):
    with pytest.raises(ToolInputError, match=said):
        xml.read(saved(tmp_path, text))


def test_a_board_does_not_go_into_an_existing_project(tmp_path):
    src = saved(tmp_path)
    with pytest.raises(ToolInputError, match="project of its own"):
        importer._board_file(src, src.with_suffix(".brd"), adding=True)
    with pytest.raises(ToolInputError, match="No Eagle board"):
        importer._board_file(src, tmp_path / "other.brd", adding=False)
    assert importer._board_file(src, None, adding=True) is None
    assert importer._board_file(src, False, adding=False) is None
    assert importer._board_file(src, None, adding=False) == src.with_suffix(".brd")


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_schematic_and_board_become_one_project(install, tmp_path):
    report = importer.convert(install, saved(tmp_path))
    board = report["board"]
    linked = board["schematic_check"]
    assert report["aligned"] and report["schematic_aligned"], json.dumps(report, indent=1)
    assert board["source_check"]["aligned"] and linked["linked"] == 4
    assert linked["board_only_parts"] == ["FID1"] and not linked["schematic_parts_not_on_board"]
    assert linked["parity"]["missing"] == 0 and linked["parity"]["other"] == {}
    assert not {"lib_footprint_issues", "lib_footprint_mismatch"} & set(board["drc"]["counts_by_type"])
    out = tmp_path / "amp_kicad"
    assert sorted(f.stem for f in (out / "amp.pretty").iterdir()) == ["FID", "R0603", "SO6"]
    placed = {f.ref: f for f in bd.footprints((out / "amp.kicad_pcb").read_text(encoding="utf-8"))}
    assert set(placed) == {"R1", "R2", "LED1", "IC1", "FID1"}
    assert placed["IC1"].path.count("/") == 2 and placed["FID1"].path is None
    assert placed["LED1"].lib_id == "amp:R0603" and placed["LED1"].pads["1"] == placed["IC1"].pads["5"]
    assert '"Footprint" "amp:SO6"' in (out / "page1.kicad_sch").read_text(encoding="utf-8")


@pytest.mark.slow
def test_a_board_that_differs_from_its_schematic_is_not_aligned(install, tmp_path):
    swapped = BOARD.replace('element="IC1" pad="5"', 'element="IC1" pad="6"')
    report = importer.convert(install, saved(tmp_path, board=swapped))
    assert report["schematic_aligned"] and not report["aligned"]
    check = report["board"]["schematic_check"]
    assert check["net_differences"]["count"] or check["pads_and_pins_that_differ"]


@pytest.mark.slow
def test_a_board_found_but_unreadable_leaves_the_schematic(install, tmp_path):
    src = saved(tmp_path, board="not a board")
    report = importer.convert(install, src)
    assert report["schematic"] and report["aligned"] and report["board"]["error"]
    with pytest.raises(Exception):  # noqa: B017 - asked for by name, it must not be passed over
        importer.convert(install, src, board=src.with_suffix(".brd"), overwrite=True)
