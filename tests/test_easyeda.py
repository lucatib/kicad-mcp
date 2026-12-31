"""import_easyeda on a project written here: a schematic of two sheets and its board.

IC1 is drawn as IC1.1 and IC1.2, one on each sheet; LED has no number in its name; two wires cross on sheet 1 without
joining; GND is a flag on one sheet and a label on the other; FID1 is on the board only.
"""
import json

import pytest

from kicad_mcp import easyeda
from kicad_mcp.altium import board as bd
from kicad_mcp.discovery import find_install
from kicad_mcp.errors import ToolInputError


def pin(number, name, x, y, dx, dy=0, kind=0, show=1):
    path = f"M {x} {y} h {dx}" if dx else f"M {x} {y} v {dy}"
    return (f"P~show~{kind}~{number}~{x}~{y}~0~gp{x}_{y}~0^^{x}~{y}^^{path}~#880000^^{show}~{x + dx}~{y + 3}~0~{name}~start~~~#0000FF"
            f"^^{show}~{x}~{y - 1}~0~{number}~end~~~#0000FF^^0~{x}~{y}^^0~M 0 0")


def part(ref, value, x, y, package, *rows, **para):
    said = "`".join(f"{k.replace('_', ' ')}`{v}" for k, v in {"package": package, **para}.items())
    texts = (f"T~N~{x - 10}~{y + 14}~0~#000080~Arial~~~~~comment~{value}~1~start~gn{ref}~0~",
             f"T~P~{x - 10}~{y - 9}~0~#000080~Arial~~~~~comment~{ref}~1~start~gr{ref}~0~")
    return "#@$".join((f"LIB~{x}~{y}~{said}~~0~g{ref}~0", *texts, *rows))


def resistor(ref, value, x, y, package="R0603"):
    return part(ref, value, x, y, package, pin(1, "1", x - 20, y, 10, show=0), pin(2, "2", x + 20, y, -10, show=0),
                f"R~{x - 10}~{y - 4}~~~20~8~#880000~1~0~none~gb{ref}~0~", Supplier_Part="C25804", Manufacturer="UNI-ROYAL")


def upright(ref, value, x, y):
    """The same resistor turned: its rows hold the turned coordinates."""
    return part(ref, value, x, y, "R0603", pin(1, "1", x, y + 20, 0, -10, show=0), pin(2, "2", x, y - 20, 0, 10, show=0),
                f"PL~{x - 4} {y - 10} {x + 4} {y - 10} {x + 4} {y + 10} {x - 4} {y + 10} {x - 4} {y - 10}~#880000~1~0~none~gb~0")


def amp(unit, numbers, x, y):
    return part(f"IC1.{unit}", "DUAL", x, y, "SO6", pin(numbers[0], "IN", x - 30, y, 10, kind=1), pin(numbers[1], "OUT", x + 30, y, -10, kind=2),
                f"PG~{x - 20} {y - 20} {x + 20} {y} {x - 20} {y + 20}~#880000~1~0~none~ga~0")


def wire(*points):
    return f"W~{' '.join(map(str, points))}~#008800~1~0~none~gw~0"


def label(name, x, y):
    return f"N~{x}~{y}~0~#0000ff~{name}~gl~start~{x + 2}~{y - 2}~Times New Roman~7pt~0"


def flag(name, x, y):
    return (f"F~part_netLabel_gnD~{x}~{y}~0~gf~0^^{x}~{y}^^{name}~#000000~{x - 10}~{y + 25}~0~start~1~Times New Roman~9pt"
            f"^^PL~{x} {y + 10} {x} {y}~#000000~1~0~none~gf1~0^^PL~{x - 9} {y + 10} {x + 9} {y + 10}~#000000~1~0~none~gf2~0")


FRAME = part("", "", 0, 0, "NONE", "R~0~0~~~800~400~#880000~1~0~none~gfr~0~", "T~L~700~390~0~#880000~Arial~~~~~comment~A title~1~start~gt~0~")
SHEET1 = [FRAME, upright("R1", "10k", 200, 220), resistor("R2", "1k", 300, 200), amp(1, (2, 3), 400, 200),
          wire(200, 200, 280, 200), label("SIG", 240, 200), wire(320, 200, 370, 200),
          wire(200, 240, 200, 250), flag("GND", 200, 250), wire(430, 200, 460, 200), label("MID", 460, 200),
          # OUT comes down across the wire between R2 and IC1: no junction, so not joined
          wire(350, 150, 350, 260), label("OUT", 350, 150), "J~200~200~2.5~#CC0000~gj~0",
          "T~L~100~100~0~#0000FF~~9pt~~~~comment~A note~1~start~gt~0~"]
SHEET2 = [amp(2, (4, 5), 200, 200), resistor("LED", "red", 300, 200), wire(170, 200, 140, 200), label("MID", 140, 200),
          wire(230, 200, 280, 200), label("OUT", 250, 200), wire(320, 200, 350, 200), label("GND", 350, 200)]


def sheet(rows):
    return {"head": {"docType": "1", "editorVersion": "6.5.22"}, "canvas": "CA~1000~1000~#FFFFFF~yes~#CCCCCC~5~1000~1000~line~5~pixel~5~0~0",
            "shape": rows, "BBox": {"x": 0, "y": 0, "width": 1000, "height": 800}, "colors": {}}


def project(*sheets):
    return {"editorVersion": "6.5.22", "docType": "5", "title": "amp", "schematics": [
        {"docType": "1", "title": f"Sheet_{k}", "dataStr": json.dumps(sheet(s)) if k % 2 else sheet(s)} for k, s in enumerate(sheets, 1)]}


def footprint(ref, value, x, y, package, pads):
    rows = [f"PAD~RECT~{x + dx}~{y + dy}~3~2~1~{net}~{n}~0~{x + dx - 1.5} {y + dy - 1} {x + dx + 1.5} {y + dy - 1} {x + dx + 1.5} {y + dy + 1} "
            f"{x + dx - 1.5} {y + dy + 1}~0~gp{ref}{n}~0~~Y~0~0~0.2~0,0" for n, dx, dy, net in pads]
    return "#@$".join((f"LIB~{x}~{y}~package`{package}`~0~~gg{ref}~1", *rows,
                       f"TEXT~P~{x}~{y - 10}~0.6~0~0~3~~4~{ref}~~~gr{ref}", f"TEXT~N~{x}~{y + 10}~0.6~0~0~3~~4~{value}~~~gv{ref}"))


def board(led_net="GND"):
    two = ((1, -3), (2, 3))
    return {"head": {"docType": "3", "editorVersion": "6.5.22", "newgId": True, "c_para": {}, "hasIdFlag": True},
            "canvas": "CA~1000~1000~#000000~yes~#FFFFFF~10~1000~1000~line~0.5~mm~1~45~~0.5~4000~3000~0~yes",
            "shape": ["TRACK~1~10~~3980 2960 4120 2960 4120 3040 3980 3040 3980 2960~ge~0",
                      footprint("R1", "10k", 4000, 3000, "R0603", [(n, dx, 0, net) for (n, dx), net in zip(two, ("GND", "SIG"))]),
                      footprint("R2", "1k", 4030, 3000, "R0603", [(n, dx, 0, net) for (n, dx), net in zip(two, ("SIG", "R2_2"))]),
                      footprint("LED", "red", 4100, 3000, "R0603", [(n, dx, 0, net) for (n, dx), net in zip(two, ("OUT", led_net))]),
                      footprint("IC1", "DUAL", 4065, 3000, "SO6", [(1, -8, -8, ""), (2, -8, 0, "R2_2"), (3, -8, 8, "MID"), (4, 8, 8, "MID"),
                                                                 (5, 8, 0, "OUT"), (6, 8, -8, "")]),
                      footprint("FID1", "", 3990, 2970, "FID", [(1, 0, 0, "")])],
            "layers": ["1~TopLayer~#FF0000~true~true~true~", "2~BottomLayer~#0000FF~true~false~true~", "3~TopSilkLayer~#FFCC00~true~false~true~",
                       "10~BoardOutLine~#FF00FF~true~false~true~", "11~Multi-Layer~#C0C0C0~true~false~true~"],
            "objects": [], "BBox": {"x": 3980, "y": 2960, "width": 140, "height": 80}, "preference": {"hideFootprints": "", "hideNets": ""},
            "DRCRULE": {"Default": {"trackWidth": 1, "clearance": 0.6, "viaHoleDiameter": 2.4, "viaHoleD": 1.2}}, "netColors": []}


NETS = {frozenset({("R1", "2"), ("R2", "1")}), frozenset({("R2", "2"), ("IC1", "2")}), frozenset({("IC1", "3"), ("IC1", "4")}),
        frozenset({("IC1", "5"), ("LED1", "1")}), frozenset({("R1", "1"), ("LED1", "2")})}


@pytest.fixture(scope="module")
def install():
    try:
        return find_install()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"KiCad not installed: {exc}")


def saved(folder, schematic=None, pcb=None):
    folder.mkdir(exist_ok=True)
    src = folder / "SCH_amp.json"
    src.write_text(json.dumps(schematic or project(SHEET1, SHEET2)), encoding="utf-8")
    if pcb:
        (folder / "PCB_new.json").write_text(json.dumps(pcb), encoding="utf-8")
    return src


def nets(*sheets):
    circuits, expected, _ = easyeda.to_circuits([easyeda._Sheet(rows, k) for k, rows in enumerate(sheets, 1)])
    return circuits, {frozenset(p) for p in expected.values()}


def test_the_nets_are_read_from_the_drawing(tmp_path):
    circuits, found = nets(*easyeda.schematics(saved(tmp_path)))
    assert found == NETS
    r1 = circuits[0].parts[0]
    assert ("LCSC", "C25804", None) in circuits[0].parts[1].fields and r1.value == "10k"
    assert {t.text for t in circuits[0].notes} == {"A title", "A note"}
    assert not [w for c in circuits for w in c.warnings if w["kind"] != "designator_changed"]


def test_crossing_wires_join_only_at_a_junction():
    rows = [resistor("R1", "1", 100, 100), resistor("R2", "2", 200, 100), upright("R3", "3", 150, 150), wire(120, 100, 180, 100), wire(150, 130, 150, 80)]
    assert frozenset({("R1", "2"), ("R2", "1")}) in nets(rows)[1]
    assert frozenset({("R1", "2"), ("R2", "1"), ("R3", "2")}) in nets([*rows, "J~150~100~2.5~#CC0000~g~0"])[1]
    touching = [*rows[:4], wire(150, 130, 150, 100)]              # one that ends on the other needs none
    assert frozenset({("R1", "2"), ("R2", "1"), ("R3", "2")}) in nets(touching)[1]


def test_two_names_on_a_net_make_it_one_on_every_sheet():
    one = [resistor("R1", "1", 100, 100), wire(120, 100, 180, 100), label("A", 130, 100), label("B", 170, 100)]
    assert frozenset({("R1", "2"), ("R2", "1"), ("R3", "1")}) in nets(
        one, [resistor("R2", "2", 100, 100), label("A", 80, 100), resistor("R3", "3", 100, 200), label("B", 80, 200)])[1]


def test_a_drawing_off_the_grid_keeps_its_nets():
    """Two pins 2 units apart: moved to the usual grid of 5 they would meet."""
    rows = [resistor("R1", "1", 100, 100), resistor("R2", "2", 100, 102), wire(120, 100, 160, 100), wire(120, 102, 160, 102)]
    circuits, found = nets(rows)
    assert len(found) == 4 and circuits[0].grid < 5 * easyeda.MM
    assert len({p.at for part in circuits[0].parts for p in part.pins}) == 4


@pytest.mark.parametrize("turn, anchor, at, angle", ((0, "start", (0, 0), 0), (0, "end", (-1, 0), 0), (270, "start", (0, 0), 90),
                                                     (90, "start", (0, 1), 90), (180, "start", (-1, 0), 0), (180, "end", (0, 0), 0)))
def test_a_turned_text_starts_where_it_reads(turn, anchor, at, angle):
    t = easyeda._text("ABC", 0, 0, turn, "9pt", anchor)
    assert (t.x / t.length, t.y / t.length) == pytest.approx(at) and t.angle == angle


def test_a_single_sheet_and_other_files(tmp_path):
    assert len(easyeda.schematics(saved(tmp_path, sheet(SHEET1)))) == 1
    with pytest.raises(ToolInputError, match="holds a board"):
        easyeda.schematics(saved(tmp_path, board()))
    (tmp_path / "x.json").write_text("not json", encoding="utf-8")
    with pytest.raises(ToolInputError, match="not an EasyEDA file"):
        easyeda.schematics(tmp_path / "x.json")
    (tmp_path / "x.epro").write_bytes(b"PK")
    with pytest.raises(ToolInputError, match="EasyEDA Pro"):
        easyeda.convert(None, tmp_path / "x.epro")


def test_the_board_beside_is_the_one_with_the_same_parts(tmp_path):
    src = saved(tmp_path, pcb=board())
    names = {"R1", "R2", "IC1", "LED"}
    other = {**board(), "shape": [footprint("U7", "x", 4000, 3000, "SO6", [(1, 0, 0, "A")])]}
    (tmp_path / "A_other.json").write_text(json.dumps(other), encoding="utf-8")
    assert easyeda.board_beside(src, names).name == "PCB_new.json"
    (tmp_path / "PCB_old.json").write_text(json.dumps(board()), encoding="utf-8")
    assert easyeda.board_beside(src, names) is None              # two of them: not ours to choose


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_schematic_and_board_become_one_project(install, tmp_path):
    report = easyeda.convert(install, saved(tmp_path, pcb=board()))
    checked = report["board"]
    linked = checked["schematic_check"]
    assert report["aligned"] and report["schematic_aligned"], json.dumps(report, indent=1)
    assert checked["source_check"]["aligned"] and linked["linked"] == 4 and linked["board_only_parts"] == ["FID1"]
    assert linked["parity"]["missing"] == 0 and linked["parity"]["other"] == {}
    assert "lib_footprint_issues" not in checked["drc"]["counts_by_type"]
    out = tmp_path / "SCH_amp_kicad"
    placed = {f.ref: f for f in bd.footprints((out / "SCH_amp.kicad_pcb").read_text(encoding="utf-8"))}
    assert set(placed) == {"R1", "R2", "LED1", "IC1", "FID1"} and placed["IC1"].path.count("/") == 2
    assert placed["R1"].pads["1"] == placed["LED1"].pads["2"] == "GND"
    assert '"Footprint" "SCH_amp:SO6"' in (out / "page1.kicad_sch").read_text(encoding="utf-8")


@pytest.mark.slow
def test_a_board_that_differs_from_its_schematic_is_not_aligned(install, tmp_path):
    report = easyeda.convert(install, saved(tmp_path, pcb=board(led_net="SIG")))
    assert report["schematic_aligned"] and not report["aligned"]
    assert report["board"]["schematic_check"]["net_differences"]["count"]


@pytest.mark.slow
def test_the_schematic_alone(install, tmp_path):
    report = easyeda.convert(install, saved(tmp_path), mode="new")
    assert report["aligned"] and "board" not in report and report["components"] == 4
