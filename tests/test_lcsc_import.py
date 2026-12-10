"""LCSC import, on a hand-made EasyEDA part (no network): symbol, footprint, 3D placement, lib tables."""

from __future__ import annotations

import json

import pytest

from kicad_mcp import lcsc_import as li
from kicad_mcp import sexpr

# A 4-pin regulator-like part: three pins on the left, a tab on the right.
SYMBOL = {
    "head": {"x": 400, "y": 300, "c_para": {"pre": "U?", "name": "TESTREG", "package": "PKG-TEST",
                                            "Manufacturer": "ACME", "Manufacturer Part": "TESTREG-33",
                                            "JLCPCB Part Class": "Basic Part"}},
    "shape": [
        "R~365~280~2~2~70~40~#880000~1~0~none~g1~0~",
        "E~370~285~1.5~1.5~#880000~1~0~#880000~g2~0",
        "PL~360~330~380~330~#880000~1~0~none~g3~0",
        "PT~M 390 325 L 395 330 L 390 335 Z~#880000~1~0~#880000~g4~0~",
        "P~show~4~1~355~290~180~g5~0^^355~290^^M355,290h10~#000000^^1~368~294~0~GND~start~~~#000^^1~364~289~0~1~end~~~#000^^0~362~290^^0~M 365 293",
        "P~show~2~2~355~300~180~g6~0^^355~300^^M355,300h10~#000000^^1~368~304~0~VOUT~start~~~#000^^1~364~299~0~2~end~~~#000^^0~362~300^^0~M",
        "P~show~1~3~355~310~180~g7~0^^355~310^^M355,310h10~#000000^^1~368~314~0~VIN~start~~~#000^^1~364~309~0~3~end~~~#000^^0~362~310^^0~M",
        "P~show~2~4~445~300~0~g8~0^^445~300^^M 445 300 h -10~#000000^^1~431~304~0~VOUT~end~~~#000^^1~435~299~0~4~start~~~#000^^0~438~300^^0~M",
    ],
}
SVG = {"gId": "g1_outline", "nodeName": "g", "attrs": {
    "c_etype": "outline3D", "uuid": "abc123", "title": "PKG-TEST-3D", "c_rotation": "0,0,180", "z": "0",
    "c_origin": "3984,2988",  # stale corner, as EasyEDA sometimes has
    "c_width": "20", "c_height": "20"},
    "childNodes": [{"nodeName": "polyline", "attrs": {"points": "3990 2990 4010 2990 4010 3010 3990 3010 3990 2990"}}]}
FOOTPRINT = {
    "head": {"x": 4000, "y": 3000, "c_para": {"package": "PKG-TEST"}},
    "shape": [
        "PAD~RECT~4010~2992~8~4~1~~1~0~0 0~0~p1~0~~Y~0",
        "PAD~RECT~4010~3000~8~4~1~~2~0~0 0~90~p2~0~~Y~0",
        "PAD~OVAL~4010~3008~4.7244~7.0866~11~~3~1.5748~0 0~0~p3~4.7244~4010 3008.7874 4010 3007.2126~Y~0",
        "PAD~POLYGON~3988~3000~8~14~1~~4~0~3984 2993 3992 2993 3992 3007 3984 3007~0~p4~0~~Y~0",
        "TRACK~0.6~3~~3994 2990 4006 2990 4006 3010~t1~0",
        "ARC~1~3~~M 3994 3010 A 2 2 0 0 1 3996 3012~~a1~0",
        "CIRCLE~4015~2988~0.5~0.2~101~c1~0~~",
        "HOLE~4000~3015~1.1811~h1~0",
        "SOLIDREGION~99~~M 3992 2992 L 4008 2992 L 4008 3008 L 3992 3008 Z~solid~s1~~~~0",
        "SVGNODE~" + json.dumps(SVG),
    ],
}
PART = {"title": "TESTREG-33", "description": "test regulator", "lcsc": {"number": "C999999"},
        "dataStr": SYMBOL, "packageDetail": {"dataStr": FOOTPRINT}}
OBJ = "v -2 -2 -0.05\nv 2 2 1.6\nv 0 0 0\n"
STEP = b"ISO-10303-21;\nHEADER;\nENDSEC;\nDATA;\nENDSEC;\nEND-ISO-10303-21;\n"


@pytest.fixture
def offline(monkeypatch):
    def get(url, binary=False, timeout=30):
        if "3dmodel" in url:
            return OBJ.encode()
        if "modules.easyeda.com" in url:
            return STEP
        raise AssertionError(f"unexpected {url}")
    monkeypatch.setattr(li, "_get", get)


def test_svg_arc_and_path():
    pieces = li._path_pieces("M 0 0 L 10 0 L 10 10 Z")
    assert pieces[0][0] == "poly" and pieces[0][2] is True and len(pieces[0][1]) == 4
    (kind, start, mid, end), = li._path_pieces("M 0 0 A 5 5 0 0 1 10 0")
    assert kind == "arc" and end == (10, 0) and abs(mid[0] - 5) < 1e-6 and abs(abs(mid[1]) - 5) < 1e-6


def test_symbol_pins_and_fields():
    node = li.build_symbol(PART, "TESTREG-33", "LCSC:PKG-TEST", {"LCSC": "C999999", "Datasheet": "", "Description": "d"})
    pins = {str(sexpr.child(p, "number")[1]): p for p in sexpr.find_all(node, "pin")}
    assert set(pins) == {"1", "2", "3", "4"}
    at = {n: sexpr.values(p, "at") for n, p in pins.items()}
    assert at["1"][2] == 0 and at["4"][2] == 180            # left pins point right, the tab pin left
    assert at["1"][1] > at["3"][1]                          # schematic y flipped: pin 1 above pin 3
    assert all(abs(v / 1.27 - round(v / 1.27)) < 1e-6 for p in at.values() for v in p[:2])  # on grid
    assert str(pins["1"][1]) == "power_in" and str(pins["3"][1]) == "input"
    props = {str(p[1]): str(p[2]) for p in sexpr.children(node, "property")}
    assert props["Reference"] == "U" and props["LCSC"] == "C999999" and props["Footprint"] == "LCSC:PKG-TEST"


def test_footprint_pads_drills_and_model():
    attrs = li.model_node(PART)
    assert attrs["outline_centre"] == (4000, 3000)
    info = li.placement(PART, attrs, OBJ)
    assert info["offset"][:2] == [0.0, 0.0]                 # the outline centre, not the stale c_origin
    assert info["offset"][2] == pytest.approx(0.05) and info["rotation"] == [0, 0, 180]
    text, stats = li.build_footprint(PART, "PKG-TEST", "${KIPRJMOD}/LCSC.3dshapes/x.step", info)
    tree = sexpr.parse(text)
    pads = {str(p[1]): p for p in sexpr.children(tree, "pad")}
    assert set(pads) == {"1", "2", "3", "4", ""}
    assert str(pads["3"][2]) == "thru_hole" and sexpr.values(pads["3"], "drill")[1:] == [pytest.approx(0.8), pytest.approx(1.2)]
    assert str(pads["4"][3]) == "custom" and str(pads[""][2]) == "np_thru_hole"
    assert sexpr.values(pads["2"], "at")[2] == -90          # EasyEDA clockwise -> KiCad counter-clockwise
    assert sexpr.values(pads["1"], "at")[:2] == [pytest.approx(2.54), pytest.approx(-2.032)]
    assert stats["through_hole"] and any(str(sexpr.value(n, "layer")) == "F.CrtYd" for n in sexpr.children(tree, "fp_rect"))
    assert sexpr.child(tree, "fp_arc") is not None and sexpr.child(tree, "model") is not None


@pytest.mark.requires_kicad
def test_import_into_project(install_dir_project, offline):
    project_dir, install = install_dir_project
    out = li.import_part(install, project_dir, "C999999", part=PART, details={"datasheet": "https://ds"})
    assert out["symbol"] == "LCSC:TESTREG-33" and out["footprint"] == "LCSC:PKG-TEST"
    assert out["registered"] == {"sym-lib-table": True, "fp-lib-table": True}
    assert (project_dir / "LCSC.3dshapes" / "PKG-TEST-3D.step").is_file()
    assert out["fields"]["MPN"] == "TESTREG-33" and out["fields"]["JLCPCB Part Class"] == "Basic Part"
    assert "easyeda.com" in out["fields"]["Source"]
    again = li.import_part(install, project_dir, "C999999", part=PART, details={})
    assert again["symbol_existed"] and again["footprint_existed"] and again["registered"]["sym-lib-table"] is False
    pcbnew = pytest.importorskip("pcbnew")
    fp = pcbnew.FootprintLoad(str(project_dir / "LCSC.pretty"), "PKG-TEST")
    assert sorted(p.GetNumber() for p in fp.Pads()) == ["", "1", "2", "3", "4"] and len(fp.Models()) == 1
    from kicad_mcp.symbols import SymbolIndex
    index = SymbolIndex(install, project_dir)
    hits = index.search("TESTREG", library="LCSC")
    assert any("TESTREG-33" in str(h) for h in hits)


def test_bad_number():
    with pytest.raises(li.ToolInputError):
        li.fetch("12345")


@pytest.fixture
def install_dir_project(tmp_path):
    from kicad_mcp import project
    from kicad_mcp.discovery import find_install
    install = find_install()
    project.create_project(install, tmp_path, "imp")
    return tmp_path, install
