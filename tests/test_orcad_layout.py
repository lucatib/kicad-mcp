"""OrCAD Layout boards (.MAX): the reader on a board built record by record, and the KiCad board written from it.

The real-board check (KiCad's parity and DRC on a Capture design with its
Layout board) needs one: set KICAD_MCP_ORCAD_MAX_DSN to a .DSN with its .MAX beside it.
"""

from __future__ import annotations

import json
import os
import struct

import pytest

from kicad_mcp import sexpr
from kicad_mcp.orcad import board as bd
from kicad_mcp.orcad import layout as lay

LAYERS = ["Conn", "TOP", "BOTTOM", "GND", "POWER", *[f"INNER{i}" for i in range(1, 13)], "SMTOP", "SMBOT",
          "SPTOP", "SPBOT", "SSTOP", "SSBOT", "ASYTOP", "ASYBOT", "DRLDWG", "DRILL", "FABDWG", "NOTES"]
L = {name: i for i, name in enumerate(LAYERS)}
X0, Y0 = 2322000, 1734000           # absolute 1/30 mil, y up


def rec(t: int, body: bytes, *names: str) -> bytes:
    out = b""
    for n in names:
        s = n.encode("cp1252") + b"\0"
        out += struct.pack("<HH", 5, len(s)) + s
    return out + struct.pack("<HH", t, len(body)) + body


def layer_rec(name: str) -> bytes:
    spacing = 180 if name in ("TOP", "BOTTOM") else 240
    return rec(6, struct.pack("<4i6i3i", 0, 0, 0, -1, *[spacing] * 6, 300, 0, 0), name, name, name)


def padstack(name: str, shapes: dict[str, tuple[int, int, int]], drill: int = 0) -> bytes:
    body = bytearray(36 + 24 * (len(LAYERS) - 1))
    for layer, (w, h, shape) in shapes.items():
        struct.pack_into("<5iHH", body, 36 + 24 * (L[layer] - 1), w, h, 0, 0, 0, shape, 0)
    if drill:
        struct.pack_into("<5iHH", body, 36 + 24 * (L["DRILL"] - 1), drill // 2, drill // 2, 0, 0, 0, 1, 0)
    return rec(7, bytes(body), name)


def footprint(name: str, pins: list[tuple[str, int, int, int]]) -> bytes:
    body = bytearray(52)
    for _name, x, y, ps in pins:
        body += struct.pack("<I2iII", 0, x, y, ps + 1, 0)
    return rec(8, bytes(body), name, *[p[0] for p in pins])


def component(ref: str, value: str, x: int, y: int, rot: float, fp: int) -> bytes:
    v = [b"\0\0\0\0", 0, x - 100, y - 100, x + 100, y + 100, x, y, 0, (fp + 1) << 16, 0, int(rot * 60), 1, 0, 0]
    return rec(10, struct.pack("<4sI6i7I", *v), ref, "PKG", value)


def net(name: str) -> bytes:
    return rec(11, struct.pack("<8hh2xh2xh2x8h", *[0] * 8, 240, 240, 600, *[0] * 8), name)


def track(net_no: int, verts: list[tuple[int, int, int, str, int]]) -> bytes:
    body = bytearray(36)
    struct.pack_into("<H", body, 28, net_no)
    struct.pack_into("<H", body, 34, len(verts))
    for x, y, w, layer, via in verts:
        body += struct.pack("<3iBBBBI", x, y, w, via, L.get(layer, 0), 0, 0, 0)
    return rec(12, bytes(body))


def obstacle(kind: int, layer: str, pts: list[tuple[int, int, int]], net_no: int = 0, parent: int = 0,
             width: int = 300, clearance: int = 0) -> bytes:
    body = bytearray(52)
    struct.pack_into("<i", body, 24, width)
    body[32], body[33] = L.get(layer, 0), kind
    struct.pack_into("<Hh", body, 38, net_no, parent)
    struct.pack_into("<H", body, 46, len(pts))
    struct.pack_into("<i", body, 48, clearance)
    for x, y, flag in pts:
        body += struct.pack("<5i", x, y, 0, flag, 0)
    return rec(13, bytes(body), "")


def text(kind: int, layer: str, s: str, x: int, y: int, parent: int, rot: float = 0) -> bytes:
    body = bytearray(55)
    struct.pack_into("<4i", body, 24, 180, 1050, x, y)
    struct.pack_into("<Hh", body, 44, int(rot * 60), parent)
    body[52], body[53] = L[layer], kind
    return rec(14, bytes(body) + s.encode() + b"\0")


@pytest.fixture
def board_file(tmp_path):
    """Two resistors (one on the bottom), a via, a free via, a pour, an outline."""
    smd = {"TOP": (600, 480, 4), "SMTOP": (675, 555, 4), "SPTOP": (600, 480, 4)}
    smd_b = {"BOTTOM": (600, 480, 4), "SMBOT": (675, 555, 4)}
    data = rec(1, b"OrCAD INC., Layout Database V9.10\0")
    data += b"".join(layer_rec(n) for n in LAYERS)
    data += padstack("VIA1", {"TOP": (375, 375, 1), "BOTTOM": (375, 375, 1), "SMTOP": (375, 375, 1)}, 360)
    data += padstack("VIA2", {"TOP": (600, 600, 1), "BOTTOM": (600, 600, 1)}, 600)
    data += padstack("R0805", smd)
    data += padstack("R0805-M", smd_b)
    # library footprint, then each part's own copy (FP_REF), the bottom one mirrored in x
    data += footprint("SM/R_0805", [("1", 0, 0, 2), ("2", 2400, 0, 2)])
    data += footprint("SM/R_0805_R1", [("1", 0, 0, 2), ("2", 2400, 0, 2)])
    data += footprint("SM/R_0805_R2", [("1", 0, 0, 3), ("2", -2400, 0, 3)])
    data += footprint("VIA2", [("FV", 0, 0, 1)])
    data += component("R1", "10K", X0 + 30000, Y0 + 30000, 90, 1)
    data += component("R2", "4K7", X0 + 60000, Y0 + 30000, 0, 2)
    data += component("~FV1", "VIA2", X0 + 45000, Y0 + 45000, 0, 3)
    data += net("VCC") + net("N0001")
    # R1.2 sits at (X0+30000, Y0+32400); a track to a via, then on the bottom to R2.1
    data += track(2, [(X0 + 30000, Y0 + 32400, 300, "TOP", 0), (X0 + 45000, Y0 + 32400, 0, "BOTTOM", 1),
                      (X0 + 60000, Y0 + 30000, 0, "", 0)])
    data += track(2, [(X0 + 45000, Y0 + 32400, 300, "BOTTOM", 0), (X0 + 60000, Y0 + 30000, 300, "", 0)])
    data += track(1, [(X0 + 45000, Y0 + 45000, 300, "TOP", 0), (X0 + 45000, Y0 + 50000, 300, "", 0)])
    w, h = 90000, 90000
    data += obstacle(lay.OB_BOARD_OUTLINE, "", [(X0, Y0, 0), (X0 + w, Y0, 0), (X0 + w, Y0 + h, 0),
                                                 (X0, Y0 + h, 0), (X0, Y0, 0)])
    data += obstacle(lay.OB_COPPER_POUR, "BOTTOM", [(X0 + 3000, Y0 + 60000, 0), (X0 + 87000, Y0 + 60000, 0),
                                                    (X0 + 87000, Y0 + 87000, 0), (X0 + 3000, Y0 + 87000, 0)],
                     net_no=1, clearance=300)
    # a mounting circle on the silkscreen: start point, centre (full circle), back to the start
    data += obstacle(lay.OB_DETAIL, "SSTOP", [(X0 + 9000, Y0 + 6000, 0), (X0 + 6000, Y0 + 6000, lay.ARC_CCW),
                                              (X0 + 9000, Y0 + 6000, 0)])
    data += obstacle(lay.OB_PLACE_OUTLINE, "", [(-600, -600, 0), (3000, -600, 0), (3000, 600, 0), (-600, 600, 0)],
                     parent=1 + 1)          # library footprint 1 (SM/R_0805_R1)
    data += text(1, "SSTOP", "&Comp", -300, 900, parent=-1)
    data += text(0, "SSTOP", "BOARD REV D", X0 + 3000, Y0 + 3000, parent=0)
    data += rec(20, b"")
    path = tmp_path / "TEST.MAX"
    path.write_bytes(data)
    return path


def test_reader(board_file):
    b = lay.read(board_file)
    assert b.version.startswith("OrCAD INC., Layout Database")
    assert [c.reference for c in b.components] == ["R1", "R2", "~FV1"]
    r1, r2, _ = b.components
    assert r1.rotation == 90 and not r1.bottom
    assert r2.bottom                       # its pads exist only on the bottom
    assert b.nets == ["VCC", "N0001"]
    assert b.tracks[0].vertices[1].via == 1   # VIA1, 1-based
    assert b.padstacks[2].layers["TOP"].w == 600 and b.padstacks[0].drill == 360
    assert b.spacing["TOP"] == 180
    assert b.net_widths["VCC"] == (240, 240, 600)
    assert b.outline().kind == lay.OB_BOARD_OUTLINE
    assert b.library_footprint(r1) == 0
    assert b.texts[1].text == "BOARD REV D"


def test_not_a_board(tmp_path):
    bogus = tmp_path / "x.MAX"
    bogus.write_bytes(b"\x01\x00\x05\x00hello")
    with pytest.raises(Exception, match="not an OrCAD Layout board"):
        lay.read(bogus)


def test_find_board_prefers_same_name_and_skips_backups(tmp_path):
    (tmp_path / "A.DSN").write_bytes(b"")
    (tmp_path / "BACKUP1.MAX").write_bytes(b"")
    assert lay.find_board(tmp_path / "A.DSN") is None
    (tmp_path / "Other.MAX").write_bytes(b"")
    assert lay.find_board(tmp_path / "A.DSN").name == "Other.MAX"
    (tmp_path / "a.max").write_bytes(b"")
    assert lay.find_board(tmp_path / "A.DSN").name == "a.max"


def test_arcs_and_circles():
    cw = bd.segments([(10, 0, 0), (0, 0, lay.ARC_CW), (0, -10, 0)])
    assert cw[0][0] == "arc"
    mx, my = cw[0][2]
    assert mx > 0 and my < 0                # clockwise from +x to -y passes the fourth quadrant
    ccw = bd.segments([(10, 0, 0), (0, 0, lay.ARC_CCW), (0, -10, 0)])
    mx, my = ccw[0][2]
    assert mx < 0 and my > 0                # the long way round
    circle = bd.segments([(10, 0, 0), (0, 0, lay.ARC_CCW), (10, 0, 0)])
    assert circle == [("circle", (0, 0), (10, 0))]
    poly = bd.flatten([(10, 0, 0), (0, 0, lay.ARC_CCW), (10, 0, 0)])
    assert len(poly) >= 30


def _board(board_file, tmp_path):
    b = lay.read(board_file)
    pins = {("R1", "1"): "/VCC", ("R1", "2"): "Net-(R1-Pad2)", ("R2", "1"): "Net-(R1-Pad2)", ("R2", "2"): "/VCC"}
    fields = {"R1": {"Value": "10k", "Tolerance": "1%"}, "R2": {"Value": "4k7"}}
    res = bd.write(b, tmp_path / "t.kicad_pcb", "t", pins, {"R1", "R2"}, fields)
    return b, res, sexpr.parse((tmp_path / "t.kicad_pcb").read_text())


def test_board_places_pads_where_layout_has_them(board_file, tmp_path):
    b, res, doc = _board(board_file, tmp_path)
    w = res["writer"]
    fps = {sexpr.as_text(next(p for p in sexpr.children(f, "property") if p[1] == "Reference")[2]): f
           for f in sexpr.children(doc, "footprint")}
    assert set(fps) == {"R1", "R2"}         # the free via is a via, not a part
    for comp in b.components[:2]:
        f = fps[comp.reference]
        fx, fy, fa = sexpr.child(f, "at")[1:4]
        a = math.radians(fa)
        for pin, (x, y) in w.pad_world(comp):
            pad = next(p for p in sexpr.children(f, "pad") if p[1] == pin.name)
            px, py = sexpr.child(pad, "at")[1:3]
            # KiCad: y down, the footprint's angle counter-clockwise on screen
            wx = fx + px * math.cos(a) + py * math.sin(a)
            wy = fy - px * math.sin(a) + py * math.cos(a)
            assert abs(wx - w.X(x)) < 1e-3 and abs(wy - w.Y(y)) < 1e-3, (comp.reference, pin.name)
    r2 = fps["R2"]
    assert sexpr.value(r2, "layer") == "B.Cu"
    assert sexpr.child(r2, "at")[3] == 180   # Layout's x-mirrored copy, in KiCad's y-flip convention
    pad = sexpr.child(fps["R1"], "pad")
    assert sexpr.child(pad, "size")[1:] == [round(1200 * bd.K, 4), round(960 * bd.K, 4)]
    assert sexpr.value(pad, "solder_mask_margin") == round(75 * bd.K, 4)
    assert sexpr.child(pad, "net")[2] == "/VCC"
    props = {p[1]: p[2] for p in sexpr.children(fps["R1"], "property")}
    assert props["Value"] == "10k" and props["Tolerance"] == "1%"
    assert props["Footprint"] == "t:SM_R_0805"


def _box(x, y, w, h):
    """A closed rectangle, mils from the board's lower left corner."""
    x, y, w, h = X0 + x * 30, Y0 + y * 30, w * 30, h * 30
    return [(x, y, 0), (x + w, y, 0), (x + w, y + h, 0), (x, y + h, 0), (x, y, 0)]


def _drawn_on(doc, layer):
    return [n for n in doc if isinstance(n, list) and str(n[0]).startswith("gr_") and sexpr.value(n, "layer") == layer]


@pytest.mark.parametrize("layer", ["DRLDWG", ""])
def test_a_slot_drawn_with_a_note_of_its_size_is_cut(board_file, tmp_path, layer):
    # FULLSER32_A; NewSig32_b draws the contour on every layer.
    with board_file.open("ab") as f:
        f.write(obstacle(lay.OB_DETAIL, layer, _box(200, 2400, 1700, 100))
                + text(0, "DRLDWG", "ASOLA 1700X100 mils DA FRES", X0 + 9000, Y0 + 73000, parent=0))
    _, res, doc = _board(board_file, tmp_path)
    [slot] = [n for n in _drawn_on(doc, "Edge.Cuts") if str(n[0]) == "gr_poly"]
    xs, ys = zip(*[p[1:3] for p in sexpr.children(sexpr.child(slot, "pts"), "xy")])
    assert max(xs) - min(xs) == pytest.approx(43.18, abs=1e-3) and max(ys) - min(ys) == pytest.approx(2.54, abs=1e-3)
    assert len(res["notes"]["slots_cut_from_notes"]) == 1 and "possible_milling" not in res["notes"]
    assert len(_drawn_on(doc, "Dwgs.User")) == 5            # the drawing and its note stay


def test_what_only_looks_like_milling_is_reported_not_cut(board_file, tmp_path):
    # QM_PUMP_B: 40 mil strokes between tracks and no note; NIKI-IRDA: a rectangle and no note.
    with board_file.open("ab") as f:
        f.write(obstacle(lay.OB_FREE, "DRLDWG", _box(200, 2400, 900, 0)[:2], width=1200)
                + obstacle(lay.OB_DETAIL, "NOTES", _box(200, 2700, 1800, 100), width=30)
                + text(0, "DRLDWG", "2 FRESATURE METALLIZZATE 320X70 mils", X0 + 9000, Y0 + 9000, parent=0))
    _, res, doc = _board(board_file, tmp_path)
    assert all(str(n[0]) == "gr_line" for n in _drawn_on(doc, "Edge.Cuts"))
    assert sorted(x.split(" ")[0] for x in res["notes"]["possible_milling"]) == ["note", "rectangle", "stroke"]


def test_an_outline_drawn_twice_is_cut_once(board_file, tmp_path):
    # RCH_LPC3250_MAINBOARD: a second outline 5 mil off the first makes KiCad drop both.
    with board_file.open("ab") as f:
        f.write(obstacle(lay.OB_BOARD_OUTLINE, "", _box(5, 0, 2995, 3000)))
    _, res, doc = _board(board_file, tmp_path)
    assert len(_drawn_on(doc, "Edge.Cuts")) == 4 and res["notes"]["outlines_drawn_twice"]


def test_board_copper_and_nets(board_file, tmp_path):
    b, res, doc = _board(board_file, tmp_path)
    nets = {n[2]: n[1] for n in sexpr.children(doc, "net")}
    segs = list(sexpr.children(doc, "segment"))
    assert len(segs) == 3                   # the width-0 ratsnest line is not copper
    # Layout's N0001 reaches R1.2 and R2.1, so it is KiCad's Net-(R1-Pad2)
    assert {sexpr.child(s, "net")[1] for s in segs[:2]} == {nets["Net-(R1-Pad2)"]}
    vias = list(sexpr.children(doc, "via"))
    assert sorted(sexpr.child(v, "drill")[1] for v in vias) == [round(360 * bd.K, 4), round(600 * bd.K, 4)]
    # the free via takes VCC from the track that starts on it
    fv = next(v for v in vias if sexpr.child(v, "drill")[1] == round(600 * bd.K, 4))
    assert sexpr.child(fv, "net")[1] == nets["/VCC"]
    zone = sexpr.child(doc, "zone")
    assert sexpr.value(zone, "layer") == "B.Cu" and sexpr.value(zone, "priority") == 1
    assert sexpr.child(zone, "net")[1] == nets["/VCC"]
    edges = [g for g in sexpr.children(doc, "gr_line") if sexpr.value(g, "layer") == "Edge.Cuts"]
    assert len(edges) == 4
    assert any(sexpr.value(c, "layer") == "F.SilkS" for c in sexpr.children(doc, "gr_circle"))
    assert any(t[1] == "BOARD REV D" for t in sexpr.children(doc, "gr_text"))
    assert res["vias_open"] == (True, False)
    assert not res["layout_nets_without_kicad_net"]
    assert sorted(p.name for p in (tmp_path / "t.pretty").iterdir()) == ["SM_R_0805.kicad_mod", "VIA2.kicad_mod"] \
        or sorted(p.name for p in (tmp_path / "t.pretty").iterdir()) == ["SM_R_0805.kicad_mod"]


def test_net_disagreement_is_reported(board_file, tmp_path):
    b = lay.read(board_file)
    # the schematic puts R2.1 on another net than R1.2: Layout's copper joins them
    pins = {("R1", "2"): "A", ("R2", "1"): "B", ("R1", "1"): "VCC", ("R2", "2"): "VCC"}
    res = bd.write(b, tmp_path / "t.kicad_pcb", "t", pins, {"R1", "R2"})
    assert any("N0001" in d for d in res["writer"].report["net_disagreements"])


def test_design_rules_follow_layout(board_file, tmp_path):
    b, res, _ = _board(board_file, tmp_path)
    rules = bd.design_rules(b, res["writer"])
    assert rules["board"]["design_settings"]["rules"]["min_clearance"] == round(180 * bd.K, 4)
    default = rules["net_settings"]["classes"][0]
    assert default["via_drill"] == round(360 * bd.K, 4) and default["track_width"] == round(300 * bd.K, 4)


@pytest.mark.requires_kicad
def test_board_loads_in_pcbnew(board_file, tmp_path):
    b, res, _ = _board(board_file, tmp_path)
    stats = bd.finish(tmp_path / "t.kicad_pcb", res["vias_open"])
    assert stats["footprints"] == 2 and stats["vias"] == 2 and stats["zones"] == 1


MAX_DSN = os.environ.get("KICAD_MCP_ORCAD_MAX_DSN")


@pytest.mark.requires_kicad
@pytest.mark.skipif(not MAX_DSN, reason="set KICAD_MCP_ORCAD_MAX_DSN to a Capture .DSN with its Layout .MAX beside it")
def test_import_real_board(tmp_path):
    from kicad_mcp.discovery import find_install
    from kicad_mcp.orcad import importer
    report = importer.convert(find_install(), MAX_DSN, tmp_path / "out", overwrite=True)
    board = report["board"]
    assert board, "no Layout board found beside the design"
    assert board["parity"]["unexplained"] == [], json.dumps(board["parity"], indent=1)[:2000]
    assert board["footprints"] > 0 and board["pads"] > 0
    assert not board["layout_nets_without_kicad_net"]
    assert (tmp_path / "out" / f"{board_name(report)}.pretty").is_dir()


def board_name(report: dict) -> str:
    from pathlib import Path
    return Path(report["board"]["board"]).stem


import math  # noqa: E402


def test_planes_take_their_own_net_then_the_rest_in_layer_order():
    from kicad_mcp.orcad.layout import _planes
    layers = [["TOP", "TOP", "TOP"], ["BOTTOM", "BOT", "BOT"], ["GND", "GND", "PLANE"],
              ["POWER", "PWR", "PLANE"], ["INNER1", "IN1", "INNER"]]
    assert _planes(layers, ["+5V", "GND"]) == {"GND": "GND", "POWER": "+5V"}
    assert _planes(layers, []) == {}
    assert _planes(layers[:2], ["GND"]) == {}
