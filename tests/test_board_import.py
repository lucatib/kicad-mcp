"""import_board on small boards written here: two resistors joined by SIG, on a 20 x 10 mm outline."""
import json

import pytest

from kicad_mcp import board_import
from kicad_mcp.discovery import find_install
from kicad_mcp.errors import CliError, ToolInputError

@pytest.fixture(scope="module")
def install():
    try:
        return find_install()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"KiCad not installed: {exc}")


EAGLE = '''<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE eagle SYSTEM "eagle.dtd">
<eagle version="9.6.2"><drawing><settings/><grid distance="0.1" unitdist="mm" unit="mm"/>
<layers>
<layer number="1" name="Top" color="4" fill="1" visible="yes" active="yes"/>
<layer number="16" name="Bottom" color="1" fill="1" visible="yes" active="yes"/>
<layer number="17" name="Pads" color="2" fill="1" visible="yes" active="yes"/>
<layer number="18" name="Vias" color="2" fill="1" visible="yes" active="yes"/>
<layer number="20" name="Dimension" color="15" fill="1" visible="yes" active="yes"/>
<layer number="21" name="tPlace" color="7" fill="1" visible="yes" active="yes"/>
<layer number="25" name="tNames" color="7" fill="1" visible="yes" active="yes"/>
<layer number="27" name="tValues" color="7" fill="1" visible="yes" active="yes"/></layers>
<board><plain>
<wire x1="0" y1="0" x2="20" y2="0" width="0.1" layer="20"/>
<wire x1="20" y1="0" x2="20" y2="10" width="0.1" layer="20"/>
<wire x1="20" y1="10" x2="0" y2="10" width="0.1" layer="20"/>
<wire x1="0" y1="10" x2="0" y2="0" width="0.1" layer="20"/></plain>
<libraries><library name="rcl"><packages><package name="R0603">
<smd name="1" x="-0.8" y="0" dx="0.8" dy="0.9" layer="1"/>
<smd name="2" x="0.8" y="0" dx="0.8" dy="0.9" layer="1"/><text x="0" y="1" size="1" layer="25">&gt;NAME</text></package></packages></library></libraries>
<attributes/><variantdefs/><classes><class number="0" name="default" width="0" drill="0"/></classes><designrules name="default"><param name="layerSetup" value="(1*16)"/></designrules><autorouter/>
<elements>
<element name="R1" library="rcl" package="R0603" value="10k" x="5" y="5"/>
<element name="R2" library="rcl" package="R0603" value="1k" x="15" y="5"/></elements>
<signals>
<signal name="SIG"><contactref element="R1" pad="2"/><contactref element="R2" pad="1"/>
<wire x1="5.8" y1="5" x2="14.2" y2="5" width="0.25" layer="1"/></signal>
<signal name="GND"><contactref element="R1" pad="1"/><contactref element="R2" pad="2"/></signal></signals>
</board></drawing></eagle>'''

PADS = '''!PADS-POWERPCB-V9.0-METRIC! DESIGN DATABASE ASCII FILE 1.0
*PCB*        GENERAL PARAMETERS OF THE PCB DESIGN

UNITS             1
MAXIMUMLAYER      2

*PARTDECAL*  ITEMS

R0603            M 0 0 0 2 1 0 0
T-0.8 0 -0.8 0 1
T0.8 0 0.8 0 2
PAD 0 3
-2 0.8 S 0
-1 0 R
0 0 R

*PARTTYPE*   ITEMS

RES R0603 RES 0 0 0 0 Y

*PART*       ITEMS

R1 RES@R0603 5 5 0 U N 0 -1 0 -1 0
R2 RES@R0603 15 5 0 U N 0 -1 0 -1 0

*ROUTE*

*SIGNAL* SIG
R1.2 R2.1
5.8 5 1 0.25 1792
14.2 5 1 0.25 1792

*SIGNAL* GND
R1.1 R2.2

*LINES*

BRD BOARD 0 0 1 0
CLOSED 5 0.1 1 0
0 0
20 0
20 10
0 10
0 0

*END*     OF ASCII OUTPUT FILE
'''


def _resistor(ref,val,x,n1,n2,i):
    return "#@$".join([f"LIB~{x}~3000~package`R0603`~0~~gge{i}~1",
     f"PAD~RECT~{x-3}~3000~3~3.5~1~{n1}~1~0~{x-4.5} 2998.25 {x-1.5} 2998.25 {x-1.5} 3001.75 {x-4.5} 3001.75~0~gge{i}1~0~~Y~0",
     f"PAD~RECT~{x+3}~3000~3~3.5~1~{n2}~2~0~{x+1.5} 2998.25 {x+4.5} 2998.25 {x+4.5} 3001.75 {x+1.5} 3001.75~0~gge{i}2~0~~Y~0",
     f"TEXT~P~{x}~2990~0.6~0~0~3~~4~{ref}~~~gge{i}3",f"TEXT~N~{x}~3010~0.6~0~0~3~~4~{val}~~~gge{i}4"])
EASYEDA = {"head":{"docType":"3","editorVersion":"6.5.22","newgId":True,"c_para":{},"hasIdFlag":True},
"canvas":"CA~1000~1000~#000000~yes~#FFFFFF~10~1000~1000~line~0.5~mm~1~45~~0.5~4000~3000~0~yes",
"shape":["TRACK~1~10~~3980 2980 4060 2980 4060 3020 3980 3020 3980 2980~gge1~0",_resistor("R1","10k",4000,"GND","SIG",2),_resistor("R2","1k",4040,"SIG","GND",3),"TRACK~1~1~SIG~4003 3000 4037 3000~gge4~0"],
"layers":["1~TopLayer~#FF0000~true~true~true~","2~BottomLayer~#0000FF~true~false~true~","3~TopSilkLayer~#FFCC00~true~false~true~","10~BoardOutLine~#FF00FF~true~false~true~","11~Multi-Layer~#C0C0C0~true~false~true~"],
"objects":[],"BBox":{"x":3980,"y":2980,"width":80,"height":40},"preference":{"hideFootprints":"","hideNets":""},"DRCRULE":{"Default":{"trackWidth":1,"clearance":0.6,"viaHoleDiameter":2.4,"viaHoleD":1.2}},"netColors":[]}


NETS = {"SIG": {("R1", "2"), ("R2", "1")}, "GND": {("R1", "1"), ("R2", "2")}}
SOURCES = {"eagle": ("b.brd", EAGLE), "pads": ("b.asc", PADS), "easyeda": ("b.json", json.dumps(EASYEDA))}


def saved(folder, kind):
    name, text = SOURCES[kind]
    path = folder / name
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.parametrize("kind", SOURCES)
def test_the_nets_are_read_from_the_source_itself(tmp_path, kind):
    assert board_import.source_netlist(saved(tmp_path, kind), kind.upper()) == NETS


def test_an_eagle_part_without_a_number_is_found_again(tmp_path):
    path = tmp_path / "b.brd"
    path.write_text(EAGLE.replace('"R2"', '"LED"'), encoding="utf-8")
    assert board_import.source_netlist(path, "EAGLE")["SIG"] == {("R1", "2"), ("LED0", "1")}
    assert board_import.eagle_designator("5") == "UNK5" and board_import.eagle_designator("1A") == "UNK1A0"


def test_short_easyeda_rows_are_filled_for_kicad(tmp_path):
    """KiCad's reader reads past the end of a short row, and crashed on it one time in two."""
    src = saved(tmp_path, "easyeda")
    copy = board_import._whole_rows(src, tmp_path / "copy")
    pieces = [p for row in json.loads(copy.read_text(encoding="utf-8"))["shape"] for p in row.split("#@$")]
    assert copy != src and min(p.count("~") for p in pieces) >= 18
    assert board_import.source_netlist(copy, "EASYEDA") == NETS
    other = saved(tmp_path, "eagle")
    assert board_import._whole_rows(other, tmp_path / "copy2") == other


def test_what_cannot_be_read_is_not_called_aligned(tmp_path):
    path = tmp_path / "old.brd"
    path.write_bytes(b"\x10\x00binary")
    assert board_import.source_netlist(path, "EAGLE") is None
    assert board_import.source_netlist(path, "ALLEGRO") is None
    assert board_import._compare(None, NETS, "Eagle")["aligned"] is None


def test_lost_joined_and_split_nets_are_found():
    compare = board_import._compare
    assert compare(NETS, {"other name": NETS["SIG"], "GND": NETS["GND"]}, "PADS")["aligned"] is True
    lost = compare(NETS, {"SIG": NETS["SIG"]}, "PADS")
    assert lost["aligned"] is False and lost["net_differences"]["first"][0]["without_a_net"] == ["R1.1", "R2.2"]
    joined = compare(NETS, {"SIG": NETS["SIG"] | NETS["GND"]}, "PADS")
    assert joined["net_differences"]["count"] == 2
    split = compare(NETS, {"a": {("R1", "2")}, "b": {("R2", "1")}, "GND": NETS["GND"]}, "PADS")
    assert split["net_differences"]["first"][0]["split"]


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(ToolInputError, match="No board"):
        board_import.convert(None, tmp_path / "none.brd")


@pytest.mark.requires_kicad
@pytest.mark.parametrize("kind", SOURCES)
def test_a_board_comes_through_whole(install, tmp_path, kind):
    r = board_import.convert(install, saved(tmp_path, kind))
    assert r["aligned"] is True and r["nets_compared"] == 2 and r["issues"] == []
    assert r["components"] == 2 and r["copper_layers"] == 2 and r["tracks"] == 1 and r["outline_closed"]
    assert r["size_mm"] == pytest.approx([20, 10], abs=0.6)
    out = tmp_path / "b_kicad"
    assert (out / "b.kicad_pcb").is_file() and (out / "b.kicad_pro").is_file()
    assert json.loads((out / "import_report.json").read_text(encoding="utf-8"))["aligned"] is True
    assert r["drc"]["unconnected_count"] == 1           # SIG is routed, GND is not
    with pytest.raises(ToolInputError, match="not empty"):
        board_import.convert(install, tmp_path / SOURCES[kind][0])


@pytest.mark.requires_kicad
def test_pads_lost_without_a_word_are_reported(install, tmp_path):
    path = tmp_path / "b.asc"
    path.write_text(PADS.replace("0 0 0 2 1 0 0\n", "0 0 0 2 1 0\n"), encoding="utf-8")    # KiCad then skips the pads
    r = board_import.convert(install, path)
    assert r["aligned"] is False and any("no pads" in i for i in r["issues"])


@pytest.mark.requires_kicad
def test_other_files_are_refused(install, tmp_path):
    path = tmp_path / "x.brd"
    path.write_text("nothing", encoding="utf-8")
    with pytest.raises((ToolInputError, CliError)):
        board_import.convert(install, path)
    assert not (tmp_path / "x_kicad").exists()
