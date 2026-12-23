"""import_pdf: a schematic PDF from any CAD program to a KiCad project.

The PDFs here are drawn by the test itself, in black only, the way many
programs print: no colour tells wires from symbols, so the grid must. The
slow test prints one of KiCad's demos to PDF, reads it back and compares the
result with KiCad's own netlist of the original.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

from kicad_mcp.errors import ToolInputError
from kicad_mcp.pdf import reader, recognise

G = 7.2          # the drawing's grid: 0.1 in, in points
H = 300          # page height in points


def test_short_glyph_followed_by_field_gap_splits_text():
    from types import SimpleNamespace
    chars = [SimpleNamespace(matrix=(0.02, 0, 0, 0.02, x, 0), adv=180)
             for x in (0, 3.6, 10.8, 14.4)]
    assert reader._pieces(chars, 327) == [chars[:2], chars[2:]]


@pytest.mark.parametrize("arrow", [False, True])
def test_coloured_pin_with_split_stem_or_touching_arrow(arrow):
    a = recognise._Recogniser(reader.Page(1, 100, 100))
    a.g, a.x0, a.y0, a.wire_color = 1, 0, 0, (0, 1, 0)
    a.out = recognise.Circuit(a.page, 1)
    a.dots, a.ladders, a.leads = set(), [], []
    a.art = [reader.Stroke([(4, -1), (4, 1)])]
    if arrow:
        a.art += [reader.Stroke([(0, 0), (-1, y)]) for y in (-1, 1)]
        a.cond = [((0, 0), (4, 0), False)]
    else:
        a.cond = [((-2, 0), (0, 0), True), ((0, 0), (2, 0), False),
                  ((2, 0), (4, 0), False)]
    a.pins_by_colour()
    assert a.pins == [((0, 0), (4, 0))]


def test_overlapping_pins_stop_at_the_wire_junction():
    a = recognise._Recogniser(reader.Page(1, 100, 100))
    a.g, a.x0, a.y0, a.wire_color = 1, 0, 0, (0, 1, 0)
    a.out = recognise.Circuit(a.page, 1)
    a.dots, a.ladders, a.leads = {(2, 0)}, [], []
    a.art = [reader.Stroke([(x, -1), (x, 1)]) for x in (0, 4)]
    a.cond = [((0, 0), (3, 0), False), ((4, 0), (2, 0), False),
              ((2, 0), (2, 3), True)]
    a.pins_by_colour()
    assert set(a.pins) == {((2, 0), (0, 0)), ((2, 0), (4, 0))}


def test_local_label_matches_power_name_on_same_sheet_only():
    def circuit(number, kind):
        c = recognise.Circuit(reader.Page(number, 100, 100), 1)
        c.parts = [recognise.Part([], [recognise.Pin((0, 0), (1, 0), "1")], ref=f"R{number}")]
        c.names = [recognise.NetName("VCC", (0, 0), kind)]
        return c

    first = circuit(1, "power")
    first.parts.append(recognise.Part([], [recognise.Pin((10, 0), (11, 0), "1")], ref="R3"))
    first.names.append(recognise.NetName("VCC", (10, 0), "label"))
    second = circuit(2, "label")
    refs = {id(p): p.ref for c in (first, second) for p in c.parts}
    nets = recognise.netlist([first, second], refs, set())
    assert {frozenset(pins) for pins in nets.values()} == {
        frozenset({("R1", "1"), ("R3", "1")}), frozenset({("R2", "1")})}


class Drawing:
    """A minimal vector PDF: strokes, filled dots and Helvetica text, in grid units (y down)."""

    def __init__(self):
        self.ops: list[str] = []

    @staticmethod
    def _p(x, y):
        return f"{x * G:.3f} {H - y * G:.3f}"

    def line(self, *pts, close=False, width=None, color=None):
        path = f"{self._p(*pts[0])} m " + " ".join(f"{self._p(*p)} l" for p in pts[1:])
        op = path + (" h" if close else "") + " S"
        if width is not None:
            op = f"{width * G:.3f} w {op}"
        if color is not None:
            op = f"{color[0]} {color[1]} {color[2]} RG {op}"
        self.ops.append(op if width is None and color is None else f"q {op} Q")

    def wire(self, a, b, color=None):
        """A wire as the short segments some programs print it in: many ends on the grid."""
        n = max(1, round(max(abs(b[0] - a[0]), abs(b[1] - a[1]))))
        for i in range(n):
            self.line((a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n),
                      (a[0] + (b[0] - a[0]) * (i + 1) / n, a[1] + (b[1] - a[1]) * (i + 1) / n), color=color)

    def rect(self, x0, y0, x1, y1):
        self.line((x0, y0), (x1, y0), (x1, y1), (x0, y1), close=True)

    def dot(self, x, y, r=0.3, color=None):
        k = 0.5523 * r
        pts = [(x + r, y), (x + r, y + k, x + k, y + r, x, y + r), (x - k, y + r, x - r, y + k, x - r, y),
               (x - r, y - k, x - k, y - r, x, y - r), (x + k, y - r, x + r, y - k, x + r, y)]
        path = f"{self._p(*pts[0])} m "
        for c in pts[1:]:
            path += f"{self._p(c[0], c[1])} {self._p(c[2], c[3])} {self._p(c[4], c[5])} c "
        fill = path + "h f"
        self.ops.append(fill if color is None else f"q {color[0]} {color[1]} {color[2]} rg {fill} Q")

    def text(self, x, y, s, size=0.85, angle=0):
        a = math.radians(angle)
        c, si = math.cos(a), math.sin(a)
        self.ops.append(f"BT /F1 {size * G:.2f} Tf {c:.4f} {si:.4f} {-si:.4f} {c:.4f} {self._p(x, y)} Tm ({s}) Tj ET")

    def pdf(self) -> bytes:
        stream = ("0 G 0 g 0.5 w 1 J 1 j\n" + "\n".join(self.ops)).encode()
        objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
                b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 420 {H}] /Contents 4 0 R "
                f"/Resources << /Font << /F1 5 0 R >> >> >>".encode(),
                b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
                b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
        out = bytearray(b"%PDF-1.4\n")
        offsets = []
        for i, body in enumerate(objs, 1):
            offsets.append(len(out))
            out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
        xref = len(out)
        out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
        out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
        out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
        return bytes(out)


def regulator() -> Drawing:
    """A supply into a resistor, a capacitor to ground, a four-pin box with an unused pin."""
    d = Drawing()
    d.line((4, 9), (4, 11))                    # supply bar
    d.text(1.2, 10.3, "VIN")
    d.wire((4, 10), (8, 10))                   # wire
    d.line((8, 10), (10, 10))                  # R1 pin 1
    d.rect(10, 9.43, 14, 10.57)                  # R1 body
    d.line((14, 10), (16, 10))                 # R1 pin 2
    d.text(11, 8.9, "R1")
    d.text(11, 12.1, "10K")
    d.wire((16, 10), (28, 10))                 # wire on to U1, through the junction
    d.wire((22, 10), (22, 12))                 # down to C1
    d.dot(22, 10)
    d.line((22, 12), (22, 12.63))               # C1 lead
    d.line((20.37, 12.63), (23.63, 12.63))         # plates
    d.line((20.37, 13.37), (23.63, 13.37))
    d.line((22, 14), (22, 13.37))
    d.text(24, 12.9, "C1")
    d.text(24, 14.3, "100nF")
    d.wire((22, 14), (22, 16))
    d.line((20, 16), (24, 16))                 # ground: shortening bars
    d.line((20.63, 16.57), (23.37, 16.57))
    d.line((21.23, 17.13), (22.77, 17.13))
    d.line((21.73, 17.7), (22.27, 17.7))
    d.text(20.6, 18.9, "GND")
    d.rect(30, 8, 38, 16)                      # U1
    d.text(30, 7.4, "U1")
    d.text(32, 17.6, "LDO")
    for (x0, x1, y, num, name, nx, inside) in ((28, 30, 10, "1", "IN", 28.4, 30.5), (28, 30, 14, "2", "EN", 28.4, 30.5),
                                               (38, 40, 10, "3", "OUT", 38.4, 35.7), (38, 40, 14, "4", "NC", 38.4, 36.4)):
        d.line((x0, y), (x1, y))
        d.text(nx, y - 0.3, num)
        d.text(inside, y + 0.3, name)
    d.line((39.63, 13.63), (40.37, 14.37))         # no-connect cross on pin 4
    d.line((39.63, 14.37), (40.37, 13.63))
    d.wire((24, 14), (28, 14))
    d.text(24.3, 13.7, "ENABLE")               # a label standing on its wire
    d.wire((40, 10), (46, 10))
    d.text(41, 9.7, "VOUT")
    return d


@pytest.fixture
def regulator_pdf(tmp_path) -> Path:
    path = tmp_path / "regulator.pdf"
    path.write_bytes(regulator().pdf())
    return path


def _circuit(path):
    pages = reader.read(path)
    assert len(pages) == 1
    return recognise.recognise(pages[0])


def test_text_split_by_kerning_is_joined(tmp_path):
    d = Drawing()
    d.ops.append("BT /F1 6 Tf 1 0 0 1 20 200 Tm [(LoR) 80 (a_RST)] TJ ET")
    p = tmp_path / "t.pdf"
    p.write_bytes(d.pdf())
    page = reader.read(p)[0]
    assert [t.text for t in page.texts] == ["LoRa_RST"]


def test_grid_is_measured_from_the_drawing():
    pts = [(3.1 + 0.93 * i, 7.0 + 0.93 * j) for i in range(0, 40, 3) for j in range(0, 30, 7)]
    pitch, x0, y0 = recognise.find_grid(pts)
    assert pitch == pytest.approx(0.93, abs=0.002)
    assert (3.1 - x0) / pitch == pytest.approx(round((3.1 - x0) / pitch), abs=0.02)


def test_assignment_takes_the_cheapest_pairs():
    import numpy as np
    cost = np.array([[1.0, 5.0, np.inf], [2.0, 1.5, np.inf], [np.inf, np.inf, 9.0]])
    assert sorted(recognise.assign(cost)) == [(0, 0), (1, 1), (2, 2)]
    assert sorted(recognise.assign(cost, skip=4)) == [(0, 0), (1, 1)]


def test_parts_pins_and_names_are_read(regulator_pdf):
    c = _circuit(regulator_pdf)
    parts = {p.ref: p for p in c.parts}
    assert set(parts) == {"R1", "C1", "U1"}
    assert parts["R1"].value == "10K" and parts["C1"].value == "100nF" and parts["U1"].value == "LDO"
    assert parts["R1"].kind == "R" and parts["C1"].kind == "C"
    assert {(p.number, p.name) for p in parts["U1"].pins} == {("1", "IN"), ("2", "EN"), ("3", "OUT"), ("4", "NC")}
    names = {(n.name, n.kind) for n in c.names}
    assert ("GND", "power") in names and ("VIN", "power") in names
    assert ("ENABLE", "label") in names and ("VOUT", "label") in names
    assert len(c.no_connects) == 1


def test_the_drawn_netlist(regulator_pdf):
    c = _circuit(regulator_pdf)
    nets = recognise.netlist([c], {id(p): p.ref for p in c.parts})
    by_pin = {pin: name for name, pins in nets.items() for pin in pins}
    u1_in = next(pins for pins in nets.values() if ("U1", "1") in pins)
    assert {("U1", "1"), ("C1", "1")} <= u1_in
    assert by_pin[("C1", "2")] == "GND"
    assert by_pin[("U1", "2")] == "ENABLE" and by_pin[("U1", "3")] == "VOUT"
    r1 = {pin for pin in by_pin if pin[0] == "R1"}
    assert len(r1) == 2
    assert {by_pin[p] for p in r1} == {"VIN", next(k for k, v in nets.items() if v is u1_in)}


def test_a_page_without_wiring_is_refused(tmp_path):
    d = Drawing()
    d.text(5, 5, "Revision history")
    p = tmp_path / "notes.pdf"
    p.write_bytes(d.pdf())
    from kicad_mcp.pdf import importer
    with pytest.raises(ToolInputError, match="No schematic could be read"):
        importer.convert(None, p, tmp_path / "out")


def test_not_a_pdf_is_refused(tmp_path):
    from kicad_mcp.pdf import importer
    p = tmp_path / "x.txt"
    p.write_text("hello")
    with pytest.raises(ToolInputError):
        importer.convert(None, p)


def test_tool_is_registered():
    import asyncio
    from kicad_mcp import server
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert "import_pdf" in tools
    assert tools["import_pdf"].annotations.read_only_hint is False


@pytest.fixture(scope="module")
def install():
    from kicad_mcp.discovery import find_install
    try:
        return find_install()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"KiCad not installed: {exc}")


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_import_writes_a_project_kicad_reads_alike(install, regulator_pdf, tmp_path):
    from kicad_mcp.pdf import importer
    out = tmp_path / "proj"
    report = importer.convert(install, regulator_pdf, out)
    assert report["aligned"], report["netlist_check"]
    assert report["assumed_power_sources"]
    assert not any(v["type"] == "power_pin_not_driven" for v in report["erc"]["by_type"])
    assert (out / "regulator.kicad_sch").is_file() and (out / "regulator.kicad_sym").is_file()
    assert report["components"] == 3

    # power symbols and PWR_FLAG carry their drawing, so it moves with them in KiCad
    from kicad_mcp import sexpr
    sheet = sexpr.parse((out / "regulator.kicad_sch").read_text(encoding="utf-8"))
    assert not list(sexpr.children(sheet, "polyline"))
    lib = {s[1]: s for s in sexpr.children(sexpr.parse((out / "regulator.kicad_sym").read_text(encoding="utf-8")), "symbol")}
    power = [s for name, s in lib.items() if name.startswith("PWR_") and name != "PWR_FLAG"]
    assert power and all(list(sexpr.find_all(s, "polyline")) for s in power)
    assert list(sexpr.find_all(lib["PWR_FLAG"], "polyline"))
    flags = [s for s in sexpr.children(sheet, "symbol") if sexpr.value(s, "lib_id", "").endswith(":PWR_FLAG")]
    assert len(flags) == len(report["assumed_power_sources"])
    for flag in flags:
        value = next(p for p in sexpr.children(flag, "property") if p[1] == "Value")
        assert not sexpr.child(sexpr.child(value, "effects"), "hide")

    with pytest.raises(ToolInputError, match="not empty"):
        importer.convert(install, regulator_pdf, out)


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_a_kicad_demo_round_trips(install, tmp_path):
    """Print a KiCad demo to PDF, import it, and compare with KiCad's netlist of the original."""
    from kicad_mcp import cli
    from kicad_mcp.altium.verify import schematic_pin_nets
    from kicad_mcp.pdf import importer
    sch = install.share_dir / "demos" / "ecc83" / "ecc83-pp.kicad_sch"
    if not sch.is_file():
        pytest.skip("KiCad's demos are not installed")
    pdf = tmp_path / "ecc83.pdf"
    cli.run_cli(install, ["sch", "export", "pdf", "-o", str(pdf), str(sch)])
    report = importer.convert(install, pdf, tmp_path / "out")
    assert report["aligned"]
    truth = schematic_pin_nets(install, sch)
    got = schematic_pin_nets(install, Path(report["schematic"]))

    def partition(nets):
        """Nets as multisets of pins; a two-pin passive's pins are interchangeable (a PDF does not number them)."""
        from collections import Counter
        out = Counter()
        for pins in nets.values():
            key = tuple(sorted((re.sub(r"(\d)[A-Z]$", r"\1", r), "~" if r[0] in "RCL" else p)
                               for r, p in pins if not r.startswith("#")))
            if len(key) > 1:
                out[key] += 1
        return out

    assert partition(truth) == partition(got)


# --- what Altium and Chinese CAD programs print (seen on Heltec's WiFi LoRa 32 V4.3) -----------


def _letters(d: Drawing, x, y, widths, over, size=0.85):
    """An overline drawn letter by letter over the first `over` letters, as Altium prints "H\\O\\L\\D\\(D3)"."""
    at = x
    for w in widths[:over]:
        d.line((at, y - 0.9 * size), (at + w * size, y - 0.9 * size))
        at += w * size


def test_an_overline_drawn_letter_by_letter_over_part_of_a_name(tmp_path):
    d = regulator()
    d.ops = [op for op in d.ops if "(EN)" not in op]
    d.text(30.5, 14.3, "EN(1)")                # pin 2 is now "EN(1)", with "EN" overlined
    _letters(d, 30.5, 14.3, [0.667, 0.722], 2)
    p = tmp_path / "over.pdf"
    p.write_bytes(d.pdf())
    u1 = next(b for b in _circuit(p).parts if b.ref == "U1")
    assert {(q.number, q.name) for q in u1.pins} >= {("2", "~{EN}(1)"), ("1", "IN")}


def test_a_supply_bar_over_a_name_is_no_overline(regulator_pdf):
    names = {n.name for n in _circuit(regulator_pdf).names}
    assert "VIN" in names and not any("~{" in n for n in names)


def test_a_pin_stops_where_a_wire_branches_off(tmp_path):
    d = Drawing()
    d.line((4, 9), (4, 11))
    d.text(1.2, 10.3, "VIN")
    d.wire((4, 10), (8, 10))
    d.line((8, 10), (10, 10))
    d.rect(10, 9.43, 14, 10.57)
    d.line((14, 10), (16, 10))                 # R1 pin 2
    d.text(11, 8.9, "R1")
    d.text(11, 12.1, "10K")
    d.line((16, 10), (19, 10))                 # one stroke on, past the branch at 17
    d.text(16.1, 11.2, "C2")                   # a designator under it, much like a pin number
    d.dot(17, 10)
    d.wire((17, 10), (17, 13))
    d.wire((17, 13), (21, 13))
    d.text(17.5, 12.7, "TAP")
    d.wire((19, 10), (23, 10))
    d.text(20, 9.7, "OUT")
    p = tmp_path / "tap.pdf"
    p.write_bytes(d.pdf())
    c = _circuit(p)
    nets = recognise.netlist([c], {id(b): b.ref for b in c.parts})
    tap = next(pins for name, pins in nets.items() if "TAP" in name.split("/"))
    assert ("R1", "2") in tap


def test_a_diode_is_numbered_by_its_triangle(tmp_path):
    d = Drawing()
    d.wire((4, 10), (8, 10))
    d.text(5, 9.7, "IN")
    d.line((8, 10), (10, 10))                  # anode lead
    d.line((10, 9), (11.6, 10), (10, 11), close=True)   # triangle pointing right
    d.line((11.6, 9), (11.6, 11))              # bar
    d.line((11.6, 10), (14, 10))               # cathode lead
    d.text(10, 8.4, "D1")
    d.text(10, 12.6, "1N4148")
    d.wire((14, 10), (18, 10))
    d.text(15, 9.7, "OUT")
    p = tmp_path / "diode.pdf"
    p.write_bytes(d.pdf())
    c = _circuit(p)
    nets = recognise.netlist([c], {id(b): b.ref for b in c.parts})
    by_pin = {pin: name for name, pins in nets.items() for pin in pins}
    assert by_pin[("D1", "1")] == "OUT" and by_pin[("D1", "2")] == "IN"     # 1 cathode, 2 anode
    assert any(w["kind"] == "pins_numbered_by_the_diode_symbol" for w in c.warnings)


def test_an_unconnected_nc_pin_is_a_no_connect_pin(tmp_path):
    c = _circuit_from(regulator(), tmp_path)
    u1 = next(b for b in c.parts if b.ref == "U1")
    kinds = {q.name: q.kind for q in u1.pins}
    assert kinds["NC"] == "no_connect" and kinds["IN"] == "passive"


def _circuit_from(d: Drawing, tmp_path, name="page.pdf"):
    p = tmp_path / name
    p.write_bytes(d.pdf())
    return _circuit(p)


def test_ticks_on_the_frame_are_no_wires(tmp_path):
    d = regulator()
    d.rect(0.3, 0.3, 58, 41.3)                 # the frame: two borders with zone ticks between
    d.rect(1.3, 1.3, 57, 40.3)
    for x in (15, 30, 45):
        d.line((x, 0.3), (x, 1.3))
    c = _circuit_from(d, tmp_path)
    assert not [w for w in c.wires if min(w[0][1], w[1][1]) < 1.5]


def test_gb2312_signs_are_read_back():
    assert reader._decoded("40MHz/\xa1\xc010ppm") == "40MHz/\u00b110ppm"
    assert reader._decoded("10\xb5F") == "10\xb5F"                          # Latin-1 left alone
    assert reader._decoded("plain") == "plain"


def _hres(d: Drawing, x, y, ref):
    d.line((x, y), (x + 2, y)); d.rect(x + 2, y - 0.57, x + 6, y + 0.57); d.line((x + 6, y), (x + 8, y))
    d.text(x + 3, y - 1.1, ref)


def _vres(d: Drawing, x, y, ref):
    d.line((x, y), (x, y + 2)); d.rect(x - 0.57, y + 2, x + 0.57, y + 6); d.line((x, y + 6), (x, y + 8))
    d.text(x + 1.2, y + 4.3, ref)


def crossings() -> Drawing:
    """Two wires crossing without a dot (two nets), two crossing on a dot (one net); wires printed in pieces."""
    d = Drawing()
    _hres(d, 2, 16, "R1"); _hres(d, 18, 16, "R2"); _vres(d, 14, 2, "R3"); _vres(d, 14, 22, "R4")
    d.wire((10, 16), (18, 16)); d.wire((14, 10), (14, 22))
    _hres(d, 30, 16, "R5"); _hres(d, 46, 16, "R6"); _vres(d, 42, 2, "R7"); _vres(d, 42, 22, "R8")
    d.wire((38, 16), (46, 16)); d.wire((42, 10), (42, 22)); d.dot(42, 16)
    return d


CROSSING_NETS = {frozenset({("R1", "2"), ("R2", "1")}), frozenset({("R3", "2"), ("R4", "1")}),
                 frozenset({("R5", "2"), ("R6", "1"), ("R7", "2"), ("R8", "1")})}


def joined(c) -> set:
    refs = {id(p): p.ref for p in c.parts}
    return {frozenset(pins) for pins in recognise.netlist([c], refs).values() if len(pins) > 1}


def _pin_at(c, ref, number):
    return next(q.at for b in c.parts if b.ref == ref for q in b.pins if q.number == number)


def test_wires_crossing_without_a_dot_stay_apart(tmp_path):
    p = tmp_path / "cross.pdf"
    p.write_bytes(crossings().pdf())
    c = _circuit(p)
    assert joined(c) == CROSSING_NETS
    # KiCad joins wires whose ends meet: no wire may end where the two cross without a dot
    x, y = _pin_at(c, "R3", "2")[0], _pin_at(c, "R1", "2")[1]
    assert not any(math.dist(q, (x, y)) < 0.1 for w in c.wires for q in w)
    assert not any(math.dist(q, (x, y)) < 0.1 for q in c.junctions)


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_a_written_crossing_stays_apart_in_kicad(install, tmp_path):
    from kicad_mcp.altium.verify import schematic_pin_nets
    from kicad_mcp.pdf import importer
    p = tmp_path / "cross.pdf"
    p.write_bytes(crossings().pdf())
    rep = importer.convert(install, p, tmp_path / "out", mode="new")
    kicad = {frozenset(pins) for pins in schematic_pin_nets(install, Path(rep["schematic"])).values()
             if len(pins) > 1}
    assert kicad == CROSSING_NETS


WIRE, BODY = (0, 0.588, 0), (0.518, 0, 0)     # KiCad's colours: wires green, symbols dark red


def grounded_caps(colour=True) -> Drawing:
    """Capacitors standing on ground symbols, as KiCad prints them: wires in a colour of their own, plates
    as thick bars whose leads stop at the bar's edge, and the ground symbol right on the lower pin's end."""
    d = Drawing()
    WIRE_, BODY_ = (WIRE, BODY) if colour else (None, None)
    for x, ref in ((10, "C1"), (20, "C2")):
        d.line((x, 10), (x, 12.1), color=BODY_)
        d.line((x - 1.6, 12.3), (x + 1.6, 12.3), width=0.4, color=BODY_)
        d.line((x - 1.6, 13.5), (x + 1.6, 13.5), width=0.4, color=BODY_)
        d.line((x, 13.7), (x, 16), color=BODY_)
        d.line((x, 16), (x, 17), (x + 1, 17), (x, 18), (x - 1, 17), (x, 17), color=BODY_)
        d.text(x + 2, 12.6, ref)
        d.text(x + 2, 14.2, "100n")
    d.wire((4, 10), (26, 10), color=WIRE_)
    for x in (4, 15, 26):
        d.wire((x, 10), (x, 4), color=WIRE_)
        d.dot(x, 10, color=WIRE_) if x == 15 else None
    d.wire((4, 4), (26, 4), color=WIRE_)
    d.text(15.5, 3.7, "VCC")
    return d


@pytest.mark.parametrize("colour", [True, False])
def test_a_capacitor_standing_on_a_ground_symbol_is_a_part(tmp_path, colour):
    p = tmp_path / "caps.pdf"
    p.write_bytes(grounded_caps(colour).pdf())
    c = _circuit(p)
    assert sorted(b.ref for b in c.parts) == ["C1", "C2"]
    assert all(len(b.pins) == 2 for b in c.parts)


def half_grid_resistor() -> Drawing:
    """Wiring on the grid, and two resistors placed half a step off it, each with its supply arrow on its pin."""
    d = Drawing()
    for y in (4, 22):
        d.line((2, y), (40, y), color=WIRE)
    for x in (2, 14, 40):
        d.line((x, 4), (x, 22), color=WIRE)
        d.dot(x, 4, color=WIRE)
        d.dot(x, 22, color=WIRE)
    for x, ref in ((24, "R1"), (32, "R2")):
        d.line((x, 9.5), (x, 10.5), color=BODY)                     # pin 1, ending half a step off the grid
        d.line((x - 0.4, 10.5), (x + 0.4, 10.5), (x + 0.4, 14.5), (x - 0.4, 14.5), close=True, color=BODY)
        d.line((x, 14.5), (x, 15.5), color=BODY)                    # pin 2
        d.line((x, 9.5), (x, 8.5), color=BODY)                      # the supply symbol: a stem and an arrow
        d.line((x - 0.3, 9), (x, 8.5), color=BODY)
        d.line((x, 8.5), (x + 0.3, 9), color=BODY)
        d.text(x - 0.6, 8.2, "+3V3")
        d.line((x, 15.5), (x, 22), color=WIRE)
        d.dot(x, 22, color=WIRE)
        d.text(x + 1, 12.6, ref)
        d.text(x + 1, 13.6, "10K")
    return d


def test_a_part_half_a_step_off_the_grid_is_read(tmp_path):
    p = tmp_path / "half.pdf"
    p.write_bytes(half_grid_resistor().pdf())
    c = _circuit(p)
    assert sorted(b.ref for b in c.parts) == ["R1", "R2"] and all(len(b.pins) == 2 for b in c.parts)
    assert abs(c.grid - 1.27) < 0.01


def labels_like_designators() -> Drawing:
    """Two resistors joined only by global labels whose name looks like a designator (TXD0), the name
    printed inside the label's outline as KiCad does."""
    d = Drawing()
    for y in (4, 24):
        d.line((2, y), (40, y), color=WIRE)
    for x in (2, 40):
        d.line((x, 4), (x, 24), color=WIRE)
        d.dot(x, 4, color=WIRE)
        d.dot(x, 24, color=WIRE)
    for x, ref in ((14, "R1"), (30, "R2")):
        d.line((x, 8), (x, 10), color=BODY)
        d.line((x - 0.4, 10), (x + 0.4, 10), (x + 0.4, 14), (x - 0.4, 14), close=True, color=BODY)
        d.line((x, 14), (x, 16), color=BODY)
        d.line((x, 16), (x, 24), color=WIRE)
        d.dot(x, 24, color=WIRE)
        d.text(x + 1, 11.6, ref)
        d.text(x + 1, 12.6, "1K")
        d.line((x, 8), (x - 3, 8), color=WIRE)
        lx = x - 3                                                 # the label, pointing both ways, name inside
        d.line((lx, 8), (lx - 0.4, 7.5), (lx - 2.8, 7.5), (lx - 3.2, 8), (lx - 2.8, 8.5), (lx - 0.4, 8.5), close=True,
               color=BODY)
        d.text(lx - 2.6, 8.3, "TXD0", size=0.6)
    return d


def test_a_label_named_like_a_designator_names_its_net(tmp_path):
    p = tmp_path / "labels.pdf"
    p.write_bytes(labels_like_designators().pdf())
    c = _circuit(p)
    assert sorted(b.ref for b in c.parts) == ["R1", "R2"]
    assert [n.name for n in c.names].count("TXD0") == 2
    assert frozenset({("R1", "1"), ("R2", "1")}) in joined(c)


def stacked_supplies(kinds=("GND", "GND", "+3V3")) -> Drawing:
    """Three supply symbols turned on their side and stacked one step apart, each on its own wire to a
    resistor."""
    d = Drawing()
    for y in (2, 28):
        d.line((2, y), (44, y), color=WIRE)
    for x in (2, 44):
        d.line((x, 2), (x, 28), color=WIRE)
        d.dot(x, 2, color=WIRE)
        d.dot(x, 28, color=WIRE)
    x = 20
    # grounds one step apart touch tip to tip, as KiCad draws them
    for k, (y, kind, to) in enumerate(zip((12, 13, 14), kinds, (7, 13, 19))):
        if kind == "GND":
            d.line((x, y), (x - 0.5, y), (x - 0.5, y + 0.5), (x - 1, y), (x - 0.5, y - 0.5), (x - 0.5, y), color=BODY)
        else:
            d.line((x, y), (x - 1, y), color=BODY)
            d.line((x - 0.5, y + 0.3), (x - 1, y), color=BODY)
            d.line((x - 1, y), (x - 0.5, y - 0.3), color=BODY)
        d.text(x - 1.3, y + 0.8, kind, size=0.6, angle=90)
        d.line((x, y), (x + 2, y), color=WIRE)
        if to != y:
            d.line((x + 2, y), (x + 2, to), color=WIRE)
        d.line((x + 2, to), (x + 6, to), color=WIRE)
        d.line((x + 6, to), (x + 7, to), color=BODY)
        d.line((x + 7, to - 0.4), (x + 11, to - 0.4), (x + 11, to + 0.4), (x + 7, to + 0.4), close=True, color=BODY)
        d.line((x + 11, to), (x + 12, to), color=BODY)
        d.line((x + 12, to), (44, to), color=WIRE)
        d.dot(44, to, color=WIRE)
        d.text(x + 8, to - 0.7, f"R{k + 1}", size=0.6)
    return d


@pytest.mark.parametrize("kinds", [("GND", "GND", "+3V3"), ("GND", "GND", "GND")])
def test_supply_symbols_side_by_side_stay_apart(tmp_path, kinds):
    p = tmp_path / "supplies.pdf"
    p.write_bytes(stacked_supplies(kinds).pdf())
    c = _circuit(p)
    assert sorted(b.ref for b in c.parts) == ["R1", "R2", "R3"]
    assert sorted(n.name for n in c.names) == sorted(kinds)
    assert len({n.at for n in c.names}) == 3


def stacked_labels() -> Drawing:
    """Global labels stacked one step apart on a part's pins, their outlines touching edge to edge, each
    name inside its own outline, and the same labels again on a second part's pins."""
    d = Drawing()
    for y in (2, 28):
        d.line((2, y), (44, y), color=WIRE)
    for x in (2, 44):
        d.line((x, 2), (x, 28), color=WIRE)
        d.dot(x, 2, color=WIRE)
        d.dot(x, 28, color=WIRE)
    for x0, ref, side in ((6, "U1", 1), (40, "U2", -1)):
        d.rect(x0 - 2, 10, x0 + 2, 18)
        d.text(x0 - 1, 9.6, ref)
        for k, (y, name) in enumerate(((12, "TXD0"), (13, "RXD0"), (14, "DISP_I2C_SDA"))):
            pin = x0 + 2 * side
            d.line((pin, y), (pin + side, y), color=BODY)
            d.text(pin + 0.2 * side - (0.6 if side < 0 else 0), y - 0.2, str(k + 1), size=0.5)
            d.line((pin + side, y), (pin + 3 * side, y), color=WIRE)
            lx = pin + 3 * side
            w = 0.6 * len(name) + 0.6
            d.line((lx, y), (lx, y - 0.5), (lx + w * side, y - 0.5), (lx + w * side, y + 0.5), (lx, y + 0.5), close=True,
                   color=BODY)
            d.text(lx + 0.2 if side > 0 else lx - w + 0.2, y + 0.3, name, size=0.6)
    return d


def test_labels_stacked_edge_to_edge_name_their_nets(tmp_path):
    p = tmp_path / "labels.pdf"
    p.write_bytes(stacked_labels().pdf())
    c = _circuit(p)
    assert sorted(b.ref for b in c.parts) == ["U1", "U2"]
    assert sorted(n.name for n in c.names) == ["DISP_I2C_SDA", "DISP_I2C_SDA", "RXD0", "RXD0", "TXD0", "TXD0"]


def supplies_named_apart() -> Drawing:
    """A ground symbol with a part number printed right under it and its own GND name a little further,
    and a supply arrow turned on its side with its name well beyond the tip, as KiCad places them."""
    d = Drawing()
    for y in (2, 28):
        d.line((2, y), (44, y), color=WIRE)
    for x in (2, 16, 36, 44):
        d.line((x, 2), (x, 28), color=WIRE)
        d.dot(x, 2, color=WIRE)
        d.dot(x, 28, color=WIRE)
    # R1, upright, its lower pin straight onto a ground symbol
    d.line((10, 8), (10, 9), color=BODY)
    d.line((9.6, 9), (10.4, 9), (10.4, 13), (9.6, 13), close=True, color=BODY)
    d.line((10, 13), (10, 14), color=BODY)
    d.line((10, 14), (10, 15), color=WIRE)
    d.line((10, 15), (10, 15.5), (10.5, 15.5), (10, 16), (9.5, 15.5), (10, 15.5), color=BODY)
    d.text(7.5, 16.4, "TLV62569DBV", size=0.6)                      # someone else's text, right under the tip
    d.text(9.2, 17.4, "GND", size=0.6)
    d.text(11, 10.6, "R1", size=0.6)
    d.line((10, 8), (10, 2), color=WIRE)
    # R2, level, its right pin wired to a supply arrow pointing right, the name two steps past the tip
    d.line((20, 20), (21, 20), color=BODY)
    d.line((21, 19.6), (25, 19.6), (25, 20.4), (21, 20.4), close=True, color=BODY)
    d.line((25, 20), (26, 20), color=BODY)
    d.line((26, 20), (28, 20), color=WIRE)
    d.line((28, 20), (29, 20), color=BODY)
    d.line((28.5, 19.7), (29, 20), color=BODY)
    d.line((29, 20), (28.5, 20.3), color=BODY)
    d.text(33.3, 21.7, "+3V3_SW", size=0.6, angle=90)
    d.text(22, 19.2, "R2", size=0.6)
    d.line((20, 20), (16, 20), color=WIRE)
    d.dot(16, 20, color=WIRE)
    return d


def test_supply_names_are_their_own(tmp_path):
    p = tmp_path / "supplies.pdf"
    p.write_bytes(supplies_named_apart().pdf())
    c = _circuit(p)
    assert sorted(b.ref for b in c.parts) == ["R1", "R2"]
    assert sorted(n.name for n in c.names) == ["+3V3_SW", "GND"]


def colourless_with_round_marks() -> Drawing:
    """A black-and-white page: wiring with junction dots on the grid, and as many small filled rounds that
    are not junctions (pin markers, the dots of symbols) a third of a step off it."""
    d = Drawing()
    for y in range(4, 29, 4):
        d.wire((2, y), (44, y))
    for x in range(2, 45, 6):
        d.wire((x, 4), (x, 28))
        for y in range(4, 29, 4):
            d.dot(x, y)
    for k in range(40):
        d.dot(4.33 + (k % 10) * 4, 5.33 + (k // 10) * 6, r=0.25)
    d.line((30, 13), (30, 14))
    d.rect(29.6, 14, 30.4, 18)
    d.line((30, 18), (30, 19))
    d.text(31, 16, "R1")
    d.wire((30, 12), (30, 13))
    d.wire((30, 19), (30, 20))
    return d


def test_round_marks_off_the_grid_do_not_set_it(tmp_path):
    p = tmp_path / "bw.pdf"
    p.write_bytes(colourless_with_round_marks().pdf())
    c = _circuit(p)
    assert abs(c.grid - 2.54) < 0.01


def numbered_pins_no_colour() -> Drawing:
    """A black-and-white page: two transistor-like parts whose pin 1 lead runs into a wire, the number "1"
    printed on the lead. Nothing joins the two pin-1 nets."""
    d = Drawing()
    for y in (2, 28):
        d.wire((2, y), (44, y))
    for x in (2, 44):
        d.wire((x, 2), (x, 28))
        d.dot(x, 2)
        d.dot(x, 28)
    for x0, ref, rr in ((12, "Q1", "R1"), (30, "Q2", "R2")):
        d.line((x0, 10), (x0, 16))                                  # the base bar
        d.line((x0, 11), (x0 + 2, 9))                               # collector
        d.line((x0, 15), (x0 + 2, 17))                              # emitter
        d.line((x0 + 2, 9), (x0 + 2, 6))
        d.line((x0 + 2, 17), (x0 + 2, 20))
        d.line((x0 - 3, 13), (x0, 13))                              # pin 1, the base lead
        d.text(x0 - 2, 12.8, "1", size=0.6)
        d.text(x0 + 2.4, 8.5, "3", size=0.6)
        d.text(x0 + 2.4, 18.5, "2", size=0.6)
        d.text(x0 + 3, 13.2, ref)
        d.wire((x0 + 2, 6), (x0 + 2, 2))
        d.dot(x0 + 2, 2)
        d.wire((x0 + 2, 20), (x0 + 2, 28))
        d.dot(x0 + 2, 28)
        d.wire((x0 - 7, 13), (x0 - 3, 13))                          # to a resistor
        d.line((x0 - 8, 13), (x0 - 7, 13))
        d.rect(x0 - 8.4, 9, x0 - 7.6, 13)
        d.line((x0 - 8, 9), (x0 - 8, 8))
        d.wire((x0 - 8, 8), (x0 - 8, 2))
        d.dot(x0 - 8, 2)
        d.text(x0 - 7.2, 11, rr)
    return d


def test_a_pin_number_is_no_net_name(tmp_path):
    p = tmp_path / "bw.pdf"
    p.write_bytes(numbered_pins_no_colour().pdf())
    c = _circuit(p)
    assert not [n.name for n in c.names if n.name.isdigit()]


def level_cap_on_ground() -> Drawing:
    """A black-and-white page: a capacitor lying level, a ground symbol right on its left pin, its right pin
    wired to a supply's net. Its leads stop at the thick plates' edges."""
    d = Drawing()
    for y in (2, 28):
        d.wire((2, y), (44, y))
    for x in (2, 44):
        d.wire((x, 2), (x, 28))
        d.dot(x, 2)
        d.dot(x, 28)
    y = 14
    d.line((20, y), (20, y - 0.5), (19.5, y - 0.5), (20, y - 1), (20.5, y - 0.5), (20, y - 0.5))   # ground, turned
    d.line((20, y), (22.1, y))
    d.line((22.3, y - 1.6), (22.3, y + 1.6), width=0.4)
    d.line((23.5, y - 1.6), (23.5, y + 1.6), width=0.4)
    d.line((23.7, y), (26, y))
    d.text(22, y - 2.2, "C1")
    d.text(17.3, y - 1.6, "GND", size=0.6)
    d.wire((26, y), (44, y))
    d.dot(44, y)
    d.text(30, y - 0.3, "VCC")
    return d


def numbered_net_labels() -> Drawing:
    """A black-and-white page in Altium's proportions (a Heltec ESP32-S3 board): a chip's pins numbered on
    their leads, a header's numbers inside its body, and every wire named by a bare number (the GPIO it
    carries) just past the pin tip. Header pin k joins chip pin k through the names 11, 12, ..."""
    d = Drawing()
    for y in (2, 40):
        d.wire((2, y), (60, y))
    for x in (2, 60):
        d.wire((x, 2), (x, 40))
        d.dot(x, 2)
        d.dot(x, 40)
    rows = [8 + 2 * k for k in range(9)]
    d.rect(34, 6, 50, 26)
    d.text(34, 5.4, "U1")
    d.rect(4, 6, 7, 26)
    d.text(4, 5.4, "J1")
    for k, y in enumerate(rows):
        d.line((30, y), (34, y))                                    # chip pin, its number on the lead
        d.text(31.55, y - 0.34, str(k + 1), size=1.82)
        d.text(34.5, y + 0.6, f"IO{k}", size=1.82)
        d.wire((20, y), (30, y))
        d.text(28.05, y - 0.34, str(k + 11), size=1.82)             # the net's name, past the tip
        d.line((7, y), (8, y))                                      # header pin, its number inside the body
        d.text(4.6, y + 0.6, str(k + 1), size=1.82)
        d.wire((8, y), (14, y))
        d.text(8.6, y - 0.34, str(k + 11), size=1.82)
    return d


def test_numbers_past_wired_pin_tips_name_nets(tmp_path):
    c = _circuit_from(numbered_net_labels(), tmp_path)
    numbers = {b.ref: sorted((q.number for q in b.pins), key=int) for b in c.parts}
    assert numbers == {"U1": [str(k) for k in range(1, 10)], "J1": [str(k) for k in range(1, 10)]}
    assert joined(c) == {frozenset({("J1", str(k)), ("U1", str(k))}) for k in range(1, 10)}


def test_pin_numbers_on_named_or_whole_nets_name_nothing(tmp_path):
    """The same page, but each wire runs from pin to pin or has a name already: its number is a pin's."""
    d = numbered_net_labels()
    for k, x in enumerate((4, 8, 12, 16)):                     # the pins 77 of four connectors
        d.wire((x, 56), (x, 64))
        d.rect(x - 0.4, 64, x + 0.4, 67)
        d.wire((x, 67), (x, 70))
        d.text(x + 0.7, 65.5, f"J{k + 11}")
        d.text(x + 0.2, 59, "77", size=0.6, angle=90)
        d.wire((x, 56), (x + 2, 56))
        d.text(x + 0.6, 55.8, f"NET{k}", size=0.6)
    c = _circuit_from(d, tmp_path)
    assert not any(n.name == "77" for n in c.names)
    assert {n.name for n in c.names} >= {"NET0", "NET1", "NET2", "NET3"} | {str(k) for k in range(11, 20)}


def test_a_value_over_the_wire_at_a_resistors_end_joins_no_nets(tmp_path):
    """No net label on the page tells the fields' colour: 100 stands on the wire like one, twice."""
    d = Drawing()
    for k, y in enumerate((6, 12)):
        x0 = 10
        d.wire((4, y), (x0, y), color=WIRE)
        d.line((x0, y), (x0 + 1, y), color=(1, 0, 0))
        zig = [(x0 + 1 + dx, y + dy) for dx, dy in ((0, 0), (1, -0.31), (2, 0.31), (3, 0))]
        for a, b in zip(zig, zig[1:]):                         # a symbol the reader knows no kind for
            d.line(a, b, color=BODY)
        d.line((x0 + 4, y), (x0 + 5, y), color=(1, 0, 0))
        d.wire((x0 + 5, y), (30, y), color=WIRE)
        d.dot(4, y, color=WIRE)
        d.dot(30, y, color=WIRE)
        d.text(x0, y - 0.2, f"R{k + 1}")
        d.text(x0 + 4, y - 0.2, "100")
        for x in (4, 30):
            d.wire((x, y), (x, y + 3), color=WIRE)
    c = _circuit_from(d, tmp_path)
    assert sorted((p.ref, p.value) for p in c.parts) == [("R1", "100"), ("R2", "100")]
    assert not any(n.name == "100" for n in c.names)


def test_a_level_capacitor_on_ground_does_not_short_it(tmp_path):
    p = tmp_path / "bw.pdf"
    p.write_bytes(level_cap_on_ground().pdf())
    c = _circuit(p)
    assert [b.ref for b in c.parts] == ["C1"] and len(c.parts[0].pins) == 2
    assert [(n.name, n.at) for n in c.names if n.name == "GND"] == [("GND", (50.8, 35.56))]


def ground_beside_a_label() -> Drawing:
    """A black-and-white page: a connector's pins, one to a ground symbol turned on its side whose name
    stands past its tip, the pin above it to a label whose name is closer to the ground symbol than its own."""
    d = Drawing()
    for y in (2, 28):
        d.wire((2, y), (44, y))
    for x in (2, 44):
        d.wire((x, 2), (x, 28))
        d.dot(x, 2)
        d.dot(x, 28)
    d.rect(10, 10, 12, 20)
    d.text(10, 9.6, "J1")
    for k, y in enumerate((12, 14, 16, 18)):
        d.line((12, y), (13, y))
        d.text(12.2, y - 0.2, str(k + 1), size=0.5)
        d.wire((13, y), (16, y))
    for y, name in ((12, "TXD0"), (14, "RXD0"), (16, "ESP_EN")):
        w = 0.6 * len(name) + 0.6
        d.line((16, y), (16, y - 0.5), (16 + w, y - 0.5), (16 + w, y + 0.5), (16, y + 0.5), close=True)
        d.text(16.2, y + 0.3, name, size=0.6)
    d.line((16, 18), (16.5, 18), (16.5, 17.5), (17, 18), (16.5, 18.5), (16.5, 18))   # ground, pointing right
    d.text(20.35, 19.3, "GND", size=0.6, angle=90)
    d.rect(30, 10, 32, 20)
    d.text(30, 9.6, "J2")
    for k, (y, name) in enumerate(((12, "TXD0"), (14, "RXD0"), (16, "ESP_EN"))):
        d.line((29, y), (30, y))
        d.text(29.2, y - 0.2, str(k + 1), size=0.5)
        w = 0.6 * len(name) + 0.6
        d.wire((26, y), (29, y))
        d.line((26, y), (26, y - 0.5), (26 - w, y - 0.5), (26 - w, y + 0.5), (26, y + 0.5), close=True)
        d.text(26 - w + 0.2, y + 0.3, name, size=0.6)
    return d


def test_a_ground_symbol_takes_the_name_past_its_tip(tmp_path):
    p = tmp_path / "bw.pdf"
    p.write_bytes(ground_beside_a_label().pdf())
    c = _circuit(p)
    names = {n.name: n.at for n in c.names if n.kind == "power"}
    assert "ESP_EN" not in names and "GND" in names


def ground_name_on_a_wire() -> Drawing:
    """A black-and-white page: a capacitor down to a wide ground symbol whose GND name, printed past its tip,
    happens to lie on a wire that runs under it to another part's pin."""
    d = Drawing()
    for y in (2, 28):
        d.wire((2, y), (44, y))
    for x in (2, 44):
        d.wire((x, 2), (x, 28))
        d.dot(x, 2)
        d.dot(x, 28)
    x = 20
    d.wire((x, 2), (x, 8))
    d.line((x, 8), (x, 10.1))
    d.line((x - 1.6, 10.3), (x + 1.6, 10.3), width=0.4)
    d.line((x - 1.6, 11.5), (x + 1.6, 11.5), width=0.4)
    d.line((x, 11.7), (x, 14))
    d.line((x, 14), (x, 14.5), (x + 1, 14.5), (x, 15.5), (x - 1, 14.5), (x, 14.5))    # ground, a step wide
    d.text(x - 0.9, 17.2, "GND", size=0.6)
    d.text(x + 2, 10.8, "C1")
    d.wire((8, 17), (36, 17))                                       # the wire the name lies on
    d.line((36, 17), (37, 17))
    d.rect(37, 16.6, 41, 17.4)
    d.line((41, 17), (42, 17))
    d.wire((42, 17), (44, 17))
    d.dot(44, 17)
    d.text(38, 16.2, "R1")
    d.line((7, 17), (8, 17))
    d.rect(3, 16.6, 7, 17.4)
    d.line((2, 17), (3, 17))
    d.dot(2, 17)
    d.text(4, 16.2, "R2")
    return d


def test_a_ground_name_lying_on_a_wire_stays_the_symbols(tmp_path):
    p = tmp_path / "bw.pdf"
    p.write_bytes(ground_name_on_a_wire().pdf())
    c = _circuit(p)
    assert sorted(b.ref for b in c.parts) == ["C1", "R1", "R2"]
    assert [n.kind for n in c.names if n.name == "GND"] == ["power"]


def orcad_colours() -> Drawing:
    """Colours as OrCAD Capture prints them: wires dark purple, junction dots magenta, part bodies red."""
    WIRE_O, DOT_O, BODY_O = (0.502, 0, 0.251), (1, 0, 1), (1, 0, 0)
    d = half_grid_resistor()
    d.ops = []
    for y in (4, 22):
        d.line((2, y), (40, y), color=WIRE_O)
    for x in (2, 14, 40):
        d.line((x, 4), (x, 22), color=WIRE_O)
        d.dot(x, 4, color=DOT_O)
        d.dot(x, 22, color=DOT_O)
    for x, ref in ((24, "R1"), (32, "R2")):
        d.line((x, 4), (x, 10), color=WIRE_O)
        d.dot(x, 4, color=DOT_O)
        d.line((x, 10), (x, 11), color=BODY_O)
        d.line((x - 0.4, 11), (x + 0.4, 11), (x + 0.4, 15), (x - 0.4, 15), close=True, color=BODY_O)
        d.line((x, 15), (x, 16), color=BODY_O)
        d.line((x, 16), (x, 22), color=WIRE_O)
        d.dot(x, 22, color=DOT_O)
        d.text(x + 1, 12.6, ref)
        d.text(x + 1, 13.6, "10K")
    return d


def test_junction_dots_in_their_own_colour_do_not_hide_the_wires(tmp_path):
    p = tmp_path / "orcad.pdf"
    p.write_bytes(orcad_colours().pdf())
    c = _circuit(p)
    assert sorted(b.ref for b in c.parts) == ["R1", "R2"] and all(len(b.pins) == 2 for b in c.parts)
    assert len(c.wires) >= 8


def run_with_a_gap() -> Drawing:
    """Two resistors whose designator and value come as one run of text with a jump between them, as
    Microsoft Print to PDF writes them: "R10" then, past a gap wider than any letter, "1K4"."""
    d = orcad_colours()
    d.ops = [op for op in d.ops if "Tj" not in op]
    for x, ref in ((24, "R10"), (32, "R11")):
        d.ops.append(f"BT /F1 {0.85 * G:.2f} Tf 1 0 0 1 {d._p(x + 1, 13)} Tm [({ref}) -2500 (1K4)] TJ ET")
    return d


def test_a_designator_and_value_in_one_run_are_read_apart(tmp_path):
    p = tmp_path / "run.pdf"
    p.write_bytes(run_with_a_gap().pdf())
    c = _circuit(p)
    assert sorted((b.ref, b.value) for b in c.parts) == [("R10", "1K4"), ("R11", "1K4")]


def test_separate_frame_edges_are_not_a_component(regulator_pdf):
    page = reader.read(regulator_pdf)[0]
    expected = {p.ref for p in recognise.recognise(page).parts}
    corners = [(0, 0), (page.width, 0), (page.width, page.height), (0, page.height)]
    page.strokes += [reader.Stroke([a, b]) for a, b in zip(corners, corners[1:] + corners[:1])]
    page.texts.append(reader.Text("A4", page.width - 10, page.height - 2, 0, 2, 3))
    c = recognise.recognise(page)
    assert {p.ref for p in c.parts} == expected
    assert all(p.box[2] - p.box[0] < page.width * 0.8 for p in c.parts)


def test_a_large_symbol_outline_with_internal_pins_is_not_a_sheet_graphic():
    page = reader.Page(1, 100, 100, texts=[
        reader.Text("U9", 12, 8, 0, 1, 2),
        reader.Text("1", 8, 12, 0, 1, 1),
        reader.Text("2", 8, 16, 0, 1, 1),
    ])
    a = recognise._Recogniser(page)
    a.g = 1
    a.art = [reader.Stroke([(10, 10), (30, 10), (30, 30), (10, 30), (10, 10)])]
    a.cond = [((12, y), (14, y), False) for y in (12, 14, 16, 18)]
    a.dots = set()
    a.out = recognise.Circuit(page, 1)

    a._outlines()

    assert len(a.art) == 1 and a.art[0].closed
    assert a.out.graphics == []


def test_pin_numbers_outside_large_part_leads_are_assigned_by_row():
    texts = [
        reader.Text("1", -1.5, 8.35, 0, 1, 1.5),
        reader.Text("2", -1.5, 12.35, 0, 1, 1.5),
        reader.Text("3", 10.5, 8.35, 0, 1, 1.5),
        reader.Text("4", 10.5, 12.35, 0, 1, 1.5),
    ]
    page = reader.Page(1, 100, 100, texts=texts)
    a = recognise._Recogniser(page)
    a.g, a.wires = 1, []
    body = recognise.Part(
        [reader.Stroke([(2, 5), (8, 5), (8, 15), (2, 15), (2, 5)])],
        [recognise.Pin((0, 8), (2, 8)), recognise.Pin((0, 12), (2, 12)),
         recognise.Pin((10, 8), (8, 8)), recognise.Pin((10, 12), (8, 12))],
        ref="U9",
    )
    a.bodies = [body]

    a.pin_texts()

    assert sorted(pin.number for pin in body.pins) == ["1", "2", "3", "4"]


def test_pin_number_beyond_an_unconnected_symbol_stub_identifies_the_pin():
    a = recognise._Recogniser(reader.Page(1, 100, 100, texts=[
        reader.Text("33", 10.5, 7.445, 90, 1, 2),
    ]))
    a.g = 1.27

    assert a._number_by((10, 10), (10, 8))


def test_numeric_pin_number_at_outline_edge_is_not_used_as_part_value():
    ref = reader.Text("U9", 14, 15, 0, 1, 2)
    value = reader.Text("EDC190", 14, 12, 0, 1, 6)
    pin_number = reader.Text("33", 22, 15, 90, 1, 1.6)
    page = reader.Page(1, 100, 100, texts=[ref, value, pin_number])
    a = recognise._Recogniser(page)
    a.g, a.wires, a.doubt = 1, [], {}
    body = recognise.Part(
        [reader.Stroke([(12, 15), (28, 15), (28, 30), (12, 30), (12, 15)])],
        [recognise.Pin((10, 20), (12, 20)), recognise.Pin((30, 20), (28, 20)),
         recognise.Pin((10, 25), (12, 25))],
        ref="U9", ref_at=ref, kind="box",
    )
    a.bodies = [body]
    a.used.add(0)

    a.values()

    assert body.value == "EDC190"


def test_a_resistor_drawn_as_separate_zigzag_segments_is_still_a_resistor():
    a = recognise._Recogniser(reader.Page(1, 100, 100))
    a.g = 1
    points = [(0, 0), (0.5, 0.5), (1.5, -0.5), (2.5, 0.5),
              (3.5, -0.5), (4.5, 0.5), (5, 0)]
    body = recognise.Part([reader.Stroke([x, y]) for x, y in zip(points, points[1:])],
                          [recognise.Pin((-1, 0), (0, 0)), recognise.Pin((6, 0), (5, 0))])

    assert a._kind(body, None) == "R"


def test_a_four_terminal_pushbutton_is_kept_as_one_component():
    texts = [reader.Text("SW1", 77.5, 81.6, 0, 1.27, 4),
             reader.Text("SW PUSHBUTTON", 77.5, 84.7, 0, 1.27, 12),
             reader.Text("1", 61.55, 80.3, 0, 1.27, 0.8),
             reader.Text("4", 74.25, 80.3, 0, 1.27, 0.8),
             reader.Text("2", 61.55, 91.52, 0, 1.27, 0.8),
             reader.Text("3", 74.25, 91.52, 0, 1.27, 0.8)]
    page = reader.Page(1, 200, 200, texts=texts)
    a = recognise._Recogniser(page)
    a.g = 1.27
    a.wires = [((57.188, 80.048), (60.998, 80.048)),
               ((57.188, 90.208), (60.998, 90.208)),
               ((73.698, 80.048), (76.238, 80.048)),
               ((73.698, 90.208), (76.238, 90.208)),
               ((76.238, 80.048), (76.238, 90.208))]
    circle = lambda x: reader.Stroke([(x + math.cos(i * math.pi / 4) * 0.75,
                                       85.11 + math.sin(i * math.pi / 4) * 0.75)
                                      for i in range(9)], curved=True)
    a.bodies = [
        recognise.Part([reader.Stroke([(63.54, 83.6), (71.16, 83.6)]),
                        reader.Stroke([(63.54, 83.6), (63.54, 83.35)]),
                        reader.Stroke([(71.16, 83.6), (71.16, 83.35)])]),
        recognise.Part([circle(64.28), reader.Stroke([(63.54, 85.11), (60.998, 85.11)])]),
        recognise.Part([circle(70.38), reader.Stroke([(71.16, 85.11), (73.698, 85.11)])]),
    ]

    a._recover_switches()

    assert len(a.bodies) == 1
    assert {p.number for p in a.bodies[0].pins} == {"1", "2", "3", "4"}
    a.designators()
    a.pin_texts()
    a.values()
    assert a.bodies[0].ref == "SW1"
    assert a.bodies[0].value == "SW PUSHBUTTON"


def stacked_offpage() -> Drawing:
    """OrCAD off-page connectors stacked a step apart: each a pair of open chevrons "<<" at a wire's end,
    its name past them; the chevrons of neighbours touch at their tips."""
    WIRE_O, BODY_O = (0.502, 0, 0.251), (1, 0, 0)
    d = orcad_colours()
    for k, name in enumerate(("SIG_A", "SIG_B", "SIG_C", "SIG_D")):
        y = 8 + k
        d.line((44, y), (50, y), color=WIRE_O)
        for x in (50, 50.5):
            d.line((x, y), (x + 0.5, y - 0.5), color=BODY_O)
            d.line((x, y), (x + 0.5, y + 0.5), color=BODY_O)
        d.text(51.2, y + 0.3, name)
    return d


def test_stacked_offpage_connectors_each_name_their_wire(tmp_path):
    p = tmp_path / "offpage.pdf"
    p.write_bytes(stacked_offpage().pdf())
    c = _circuit(p)
    named = {n.name: n.at for n in c.names if n.name.startswith("SIG_")}
    assert sorted(named) == ["SIG_A", "SIG_B", "SIG_C", "SIG_D"]
    assert len(set(named.values())) == 4
    assert all(b.ref for b in c.parts)


def ground_beside_named_connectors() -> Drawing:
    """A ground symbol drawn as bars, its name hidden, right beside a downward OrCAD off-page connector
    whose name is printed vertically below its chevrons: the name is the connector's, not the ground's."""
    WIRE_O, BODY_O = (0.502, 0, 0.251), (1, 0, 0)
    d = orcad_colours()
    for x, name in ((46, "RESET"), (48, "OSC_OUT")):
        d.line((x, 4), (x, 9), color=WIRE_O)
        for y in (9, 9.5):
            d.line((x, y), (x - 0.5, y + 0.5), color=BODY_O)
            d.line((x, y), (x + 0.5, y + 0.5), color=BODY_O)
        d.text(x + 0.3, 10.2, name, angle=-90)
    d.line((42, 4), (42, 9), color=WIRE_O)                       # the ground: shrinking bars at a wire's end
    d.line((40, 9), (44, 9), color=BODY_O)
    d.line((40.6, 9.6), (43.4, 9.6), color=BODY_O)
    d.line((41.2, 10.2), (42.8, 10.2), color=BODY_O)
    return d


def test_a_ground_symbol_does_not_take_a_connectors_name(tmp_path):
    p = tmp_path / "gnd.pdf"
    p.write_bytes(ground_beside_named_connectors().pdf())
    c = _circuit(p)
    at = {n.name: n.at for n in c.names}
    assert at.get("RESET", (0, 0))[0] == pytest.approx(46 * 2.54, abs=0.1)
    assert at.get("OSC_OUT", (0, 0))[0] == pytest.approx(48 * 2.54, abs=0.1)
    assert any(n.name == "GND" and abs(n.at[0] - 42 * 2.54) < 0.1 for n in c.names)


def stacked_offpage_left() -> Drawing:
    """OrCAD off-page connectors stacked, pointing left, their names right-aligned before the chevrons: the
    longer name in one row reaches nearer the next row's chevrons than that row's own short name."""
    WIRE_O, BODY_O = (0.502, 0, 0.251), (1, 0, 0)
    d = orcad_colours()
    for k, name in enumerate(("mIO10", "mIO9", "mIO8", "mIO7")):
        y = 8 + 2 * k
        d.line((54, y), (60, y), color=WIRE_O)
        for x in (54, 53):
            d.line((x, y), (x - 1, y - 1), color=BODY_O)
            d.line((x, y), (x - 1, y + 1), color=BODY_O)
        d.text((51.83 if k == 0 else 50.76) - 1.09 * len(name), y + 0.83, name, size=1.8)
    return d


def test_stacked_connectors_take_the_name_on_their_own_row(tmp_path):
    p = tmp_path / "offpage_left.pdf"
    p.write_bytes(stacked_offpage_left().pdf())
    c = _circuit(p)
    named = {n.name: round(n.at[1] / 2.54) for n in c.names if n.name.startswith("mIO")}
    assert named == {"mIO10": 8, "mIO9": 10, "mIO8": 12, "mIO7": 14}


def two_cell_battery() -> Drawing:
    """A battery as OrCAD draws it: long, short, long, short plates; a lead on each outer plate."""
    WIRE_O, BODY_O = (0.502, 0, 0.251), (1, 0, 0)
    d = orcad_colours()
    y = 6
    d.line((44, y), (48, y), color=WIRE_O)
    d.line((48, y), (50, y), color=BODY_O)
    for x, h in ((50, 1.8), (51.4, 1.0), (52.8, 1.8), (54, 1.0)):
        d.line((x, y - h), (x, y + h), color=BODY_O)
    d.line((54, y), (56, y), color=BODY_O)
    d.line((56, y), (60, y), color=WIRE_O)
    d.text(50, y - 2.4, "BT1")
    d.text(50, y + 3, "CR2032")
    return d


def test_a_battery_is_not_a_ground_symbol(tmp_path):
    p = tmp_path / "bat.pdf"
    p.write_bytes(two_cell_battery().pdf())
    c = _circuit(p)
    bt = [b for b in c.parts if b.ref == "BT1"]
    assert bt and len(bt[0].pins) == 2
    assert not [n for n in c.names if n.name == "GND"]


def box_with_inner_drawing() -> Drawing:
    """An OrCAD part whose outline holds a drawing of its own (a TVS array: diodes joined by lines in the
    body's colour); only the red leads that stick out of the outline are pins."""
    WIRE_O, BODY_O, PIN_O = (0.502, 0, 0.251), (0, 0, 1), (1, 0, 0)
    d = orcad_colours()
    d.line((48, 4), (58, 4), (58, 9), (48, 9), close=True, color=BODY_O)
    d.line((50, 5), (56, 5), color=BODY_O)                       # lines inside, between the diodes
    d.line((50, 5), (50, 6), color=BODY_O)
    d.line((56, 5), (56, 6), color=BODY_O)
    d.line((53, 4), (53, 6), color=BODY_O)
    for x in (50, 53, 56):
        d.line((x - 0.8, 6), (x + 0.8, 6), (x, 7), close=True, color=BODY_O)
        d.line((x, 7), (x, 9), color=BODY_O)
        d.line((x, 9), (x, 10), color=PIN_O)
        d.text(x - 0.6, 10, str((x - 47) // 3 + 1), size=0.6)
        d.line((x, 10), (x, 13), color=WIRE_O)
    for x, n in ((53.2, "1"), (50.2, "2"), (53.2, "3"), (56.2, "4")):   # the pin names, printed inside
        d.text(x, 4.6 if n == "1" else 8.6, n, size=0.6)
    d.line((53, 4), (53, 3), color=PIN_O)
    d.text(52.4, 3.2, "1", size=0.6)
    d.line((53, 3), (53, 1), color=WIRE_O)
    d.text(58.5, 3.5, "U3")
    d.text(58.5, 10, "SP0503")
    return d


def test_lines_drawn_inside_an_outline_are_not_pins(tmp_path):
    p = tmp_path / "tvs.pdf"
    p.write_bytes(box_with_inner_drawing().pdf())
    c = _circuit(p)
    u = [b for b in c.parts if b.ref == "U3"]
    assert u and sorted(q.number for q in u[0].pins) == ["1", "2", "3", "4"]



def bw_transistor(base_arrow=False) -> Drawing:
    """A black-and-white print of an NPN transistor drawn as OrCAD draws it, in its proportions: the base bar
    (four steps) and its stub (two) are straight lines from grid point to grid point, like wires; the
    collector and emitter slant onto the bar and end on it between grid points."""
    d = Drawing()
    for y in (4, 22):
        d.line((2, y), (40, y))
    for x in (2, 40):
        d.line((x, 4), (x, 22))
        d.dot(x, 4)
        d.dot(x, 22)
    d.line((20, 10), (20, 14))                                   # the base bar, its stub to the left
    d.line((20, 12), (18, 12))
    d.line((22, 10), (20, 11.4))                                 # collector, onto the bar
    d.line((20, 12.6), (22, 14))                                 # emitter, onto the bar
    d.line((22, 14), (21.2, 13.8), (21.6, 13.2), close=True)     # the emitter's arrow
    d.ops[-1] = d.ops[-1].replace(" S", " B")
    d.line((22, 10), (22, 8))                                    # collector pin
    d.line((22, 14), (22, 16))                                   # emitter pin
    if base_arrow:                                               # OrCAD marks the pin with a small filled arrow
        d.line((18, 12), (17.4, 11.4), (17.4, 12.6), close=True)
        d.ops[-1] = d.ops[-1].replace(" S", " B")
    d.line((18, 12), (16, 12))                                   # base pin
    d.line((22, 8), (22, 4))
    d.dot(22, 4)
    d.line((22, 16), (22, 22))
    d.dot(22, 22)
    d.text(23.5, 11.3, "Q1")
    d.text(23.5, 12.8, "BC817")
    d.line((16, 12), (10, 12))
    d.line((10, 12), (10, 13))                                   # R1 from the base down to the lower rail
    d.line((9.6, 13), (10.4, 13), (10.4, 17), (9.6, 17), close=True)
    d.line((10, 17), (10, 18))
    d.line((10, 18), (10, 22))
    d.dot(10, 22)
    d.text(11, 14.6, "R1")
    d.text(11, 15.6, "10K")
    return d


def test_a_transistor_keeps_its_pins_without_colour(tmp_path):
    c = _circuit_from(bw_transistor(), tmp_path)
    q = [b for b in c.parts if b.ref == "Q1"]
    assert q and len(q[0].pins) == 3


def test_a_pins_arrow_is_no_part_of_its_own(tmp_path):
    c = _circuit_from(bw_transistor(base_arrow=True), tmp_path)
    assert sorted(b.ref for b in c.parts) == ["Q1", "R1"]
    q = [b for b in c.parts if b.ref == "Q1"][0]
    r = [b for b in c.parts if b.ref == "R1"][0]
    base = [p for p in q.pins if abs(p.at[1] - 12 * 2.54) < 0.1]
    top = min(r.pins, key=lambda p: p.at[1])
    assert len(q.pins) == 3 and base
    assert any({("Q1", base[0].number), ("R1", top.number)} <= n for n in joined(c))


def bw_opamp() -> Drawing:
    """A black-and-white print of an op-amp drawn as OrCAD draws it: the slanted sides are symbol strokes, the
    upright side a straight line from grid point to grid point like a wire, with the inputs' small arrows
    on it."""
    d = Drawing()
    d.line((10, 4), (10, 18))                                    # the upright side
    d.line((10, 18), (16, 11))
    d.line((16, 11), (10, 4))
    for y, n in ((6, "1"), (16, "3")):
        d.line((10, y), (9.4, y - 0.6), (9.4, y + 0.6), close=True)
        d.ops[-1] = d.ops[-1].replace(" S", " B")
        d.line((10, y), (8, y))
        d.text(7.6, y - 0.3, n, size=0.6)
        d.line((8, y), (3, y))
        d.line((3, y), (3, y + 1))
        d.line((2.6, y + 1), (3.4, y + 1), (3.4, y + 4), (2.6, y + 4), close=True)
        d.line((3, y + 4), (3, y + 5))
        d.text(4, y + 2.4, "R1" if n == "1" else "R2")
    d.line((16, 11), (18, 11))
    d.text(17.6, 10.6, "4", size=0.6)
    d.line((18, 11), (24, 11))
    d.dot(24, 11)
    d.line((24, 4), (24, 20))
    d.text(12, 9.6, "U4")
    d.text(12, 12.6, "LM321")
    return d


def test_an_upright_side_drawn_like_a_wire_closes_its_symbol(tmp_path):
    c = _circuit_from(bw_opamp(), tmp_path)
    u = [b for b in c.parts if b.ref == "U4"]
    assert u and sorted(q.number for q in u[0].pins) == ["1", "3", "4"]
    assert not any({("U4", "1"), ("U4", "3")} <= n for n in joined(c))


def test_a_wire_from_a_symbol_to_a_ground_stays_a_wire(tmp_path):
    """The emitter's short wire runs from its slanted stroke's end straight to a ground symbol's stem: both its
    ends are symbol strokes' ends, but of two symbols, so it closes no outline."""
    d = bw_opamp()
    d.ops = []
    d.line((20, 10), (20, 14))                                   # base bar
    d.line((14, 12), (20, 12))                                   # base lead, from the grid to the bar
    d.line((20, 11.4), (22, 10))                                 # collector, slanting from the bar
    d.line((20, 12.6), (22, 14))                                 # emitter
    d.line((22, 10), (22, 6))
    d.line((22, 14), (22, 16))                                   # the emitter's wire, to the ground below
    d.line((22, 16), (22, 17), (23, 17), (22, 18), (21, 17), (22, 17))
    d.line((14, 12), (8, 12))
    d.line((22, 6), (30, 6))
    d.text(23.5, 11.3, "Q1")
    d.text(23.5, 12.8, "BC817")
    c = _circuit_from(d, tmp_path)
    q = [b for b in c.parts if b.ref == "Q1"]
    assert q and len(q[0].pins) == 3


def test_text_of_only_spaces_is_dropped():
    """Datasheets write runs of spaces as text: they leave nothing behind, and no crash."""
    blank = reader.Text("   ", 10.0, 20.0, 0, 2.0, 3.0, stops=[0.0, 1.0, 2.0, 3.0])
    word = reader.Text(" VCC", 30.0, 20.0, 0, 2.0, 4.0, stops=[0.0, 1.0, 2.0, 3.0, 4.0])
    out = reader._join([blank, word])
    assert [t.text for t in out] == ["VCC"]
    assert out[0].x == pytest.approx(31.0)


def with_a_diode() -> Drawing:
    """A diode as Altium prints it: its line runs on through the triangle, and "D1", which looks like a pad
    number, stands beside it."""
    d = orcad_colours()
    wire, body = (0.502, 0, 0.251), (1, 0, 0)
    d.dot(8, 4, color=(1, 0, 1))
    d.dot(8, 22, color=(1, 0, 1))
    d.line((8, 4), (8, 10), color=wire)
    d.line((8, 15), (8, 22), color=wire)
    for a, b in ((10, 11), (11, 14), (14, 15)):
        d.line((8, a), (8, b), color=body)
    d.line((7.1, 11.6), (8.9, 11.6), (8, 13), close=True, color=body)
    d.line((7.1, 13), (8.9, 13), color=body)
    d.text(9.2, 12.6, "D1")
    return d


def test_a_diode_with_its_line_drawn_through_keeps_both_pins(tmp_path):
    c = _circuit_from(with_a_diode(), tmp_path)
    parts = {p.ref: p for p in c.parts}
    assert set(parts) == {"D1", "R1", "R2"}
    assert len(parts["D1"].pins) == 2
    (xa, ya), (xb, yb) = (p.at for p in parts["D1"].pins)
    assert abs(xa - xb) < 0.1 * c.grid and abs(ya - yb) == pytest.approx(5 * c.grid, abs=0.1 * c.grid)


def test_a_thick_line_in_the_wires_colour_is_a_bus(tmp_path):
    d = orcad_colours()
    wire = (0.502, 0, 0.251)
    d.line((52, 3), (52, 22), width=0.35, color=wire)
    for y in (8, 12):
        d.line((44, y), (51, y), color=wire)
        d.line((51, y), (52, y - 1), color=wire)
    c = _circuit_from(d, tmp_path)
    ends = {round((p[0] - c.origin[0]) / c.grid - round((c.wires[0][0][0] - c.origin[0]) / c.grid)) for w in c.wires for p in w}
    assert max(ends) - min(ends) == 49                         # x = 2 to 51: neither the bus nor its entries
    assert len(c.buses) == 1 and len(c.bus_entries) == 2 and not c.graphics


def test_wires_take_the_colour_the_dots_sit_on(tmp_path):
    d = orcad_colours()
    d.ops = [op.replace("1 0 1 rg", "1 0 0 rg") for op in d.ops]   # dots painted like the parts, as Altium's maroon ones
    c = _circuit_from(d, tmp_path)
    assert c.wire_color == pytest.approx((0.502, 0, 0.251), abs=0.01)
    assert sorted(p.ref for p in c.parts) == ["R1", "R2"]


def test_a_page_without_dots_takes_the_colour_of_the_other_pages(tmp_path):
    whole, bare = orcad_colours(), orcad_colours()
    bare.ops = [op for op in bare.ops if " c " not in op]
    pages = []
    for name, d in (("a.pdf", whole), ("b.pdf", bare)):
        (tmp_path / name).write_bytes(d.pdf())
        pages += reader.read(tmp_path / name)
    assert recognise.recognise(pages[1]).wire_color is None
    first, second = recognise.recognise_pages(pages)
    assert second.wire_color == first.wire_color is not None


def test_the_grid_holds_across_a_large_sheet():
    pitch = 1.31537
    pts = [(2.0 + pitch * i, 1.0 + pitch * j) for i in range(0, 900, 7) for j in range(0, 600, 41)]
    found, x0, _ = recognise.find_grid(pts)
    far = (2.0 + pitch * 896 - x0) / found
    assert far == pytest.approx(round(far), abs=0.01)


def _bare(texts=()):
    a = recognise._Recogniser(reader.Page(1, 100, 100, texts=list(texts)))
    a.g, a.x0, a.y0, a.wire_color = 1, 0, 0, None
    a.out = recognise.Circuit(a.page, 1)
    a.dots, a.ladders, a.leads, a.art, a.cond = set(), [], [], [], []
    return a


@pytest.mark.parametrize("dot", [False, True])
def test_a_port_drawn_line_by_line_is_no_wiring(dot):
    a = _bare()
    a.art = [reader.Stroke([(0, 0), (1, -1)]), reader.Stroke([(0, 0), (1, 1)])]
    outline = [((1, -1), (4, -1), False), ((4, -1), (4, 1), False), ((4, 1), (1, 1), False)]
    wire = ((-6, 0), (0, 0), False)
    a.cond = [*outline, wire]
    if dot:                                                    # a junction on a corner: they are wires after all
        a.dots = {(4, 1)}
    a._pentagons()
    if dot:
        assert a.cond == [*outline, wire]
    else:
        assert a.cond == [wire] and len(a.art) == 1 and a.art[0].closed


def test_resistors_stacked_beside_a_ground_bar_come_apart():
    a = _bare()
    box = lambda y: reader.Stroke([(2, y - .4), (5, y - .4), (5, y + .4), (2, y + .4), (2, y - .4)])  # noqa: E731
    pins = [recognise.Pin((x, y), (xi, y)) for y in (0, 1) for x, xi in ((0, 2), (7, 5))]
    ground = recognise.Pin((8, 3), (8, 2.4))
    bar = reader.Stroke([(7.5, 2.4), (8.5, 2.4)])
    parts, rest = a._apart_boxes(recognise.Part([box(0), box(1), bar], [*pins, ground]))
    assert [p.kind for p in parts] == ["R", "R"] and all(len(p.pins) == 2 for p in parts)
    assert rest.art == [bar] and rest.pins == [ground]


def test_pins_that_enter_a_valves_envelope_stay_pins():
    a = recognise._Recogniser(reader.Page(1, 100, 100))
    a.g, a.x0, a.y0, a.wire_color = 1, 0, 0, (0, 1, 0)
    a.out = recognise.Circuit(a.page, 1)
    a.dots, a.ladders, a.leads = set(), [], []
    a.art = [reader.Stroke([(-3, 3), (0, 5), (3, 3)]), reader.Stroke([(-1, 4), (0, 3.5), (1, 4)])]     # envelope, heater
    a.cond = [((x, 4), (x, 8), False) for x in (-1, 1)] + [((-1, 8), (1, 8), True)]
    a.pins_by_colour()
    assert set(a.pins) == {((-1, 8), (-1, 4)), ((1, 8), (1, 4))}


def black_capacitors(shift: float = 0.0) -> Drawing:
    """A row of capacitors between two rails, in black only: plates on the grid, touching their neighbours', and
    much thinner than the wires, whose first piece lies over the capacitor's pin."""
    d = Drawing()
    thick, hair = 0.1, 0.01
    xs = [10 + shift + 2 * k for k in range(5)]
    for y in (5 + shift, 12 + shift):
        d.line((xs[0], y), (xs[-1], y), width=thick)
    for x in xs:
        for rail, plate, way in ((5 + shift, 8 + shift, -1), (12 + shift, 9 + shift, 1)):
            d.line((x - 1, plate), (x + 1, plate), width=hair)
            d.line((x, plate), (x, plate + 1.5 * way), width=thick)          # the pin, and more than it
            d.line((x, plate + way), (x, rail), width=thick)
        if x not in (xs[0], xs[-1]):
            d.dot(x, 5 + shift, r=0.1)
            d.dot(x, 12 + shift, r=0.1)
        d.text(x + 0.2, 10.4 + shift, f"C{int(x)}", size=0.5)
    for y in range(18, 36):                                    # the rest of the sheet, on the grid
        for x in range(4, 50):
            d.line((x, y), (x + 1, y), width=thick)
        d.line((4, y), (4, y + 1), width=thick)
    return d


@pytest.mark.parametrize("shift", [0.0, 0.3])
def test_capacitors_with_hairline_plates_on_or_off_the_grid(tmp_path, shift):
    c = _circuit_from(black_capacitors(shift), tmp_path)
    caps = [p for p in c.parts if p.ref.startswith("C")]
    assert len(caps) == 5 and all(p.kind == "C" and len(p.pins) == 2 for p in caps)
    nets = recognise.netlist([c], {id(p): p.ref for p in c.parts})
    rails = [pins for pins in nets.values() if len(pins) == 5]
    assert len(rails) == 2 and all({r for r, _ in pins} == {p.ref for p in caps} for pins in rails)


def test_a_straight_plate_before_an_arc_is_no_wire(tmp_path):
    """In black only, the straight plate of an electrolytic lies on the grid like a wire across the lead's end."""
    d = Drawing()
    for k in range(4):
        x = 10 + 6 * k
        d.line((x, 4), (x, 8))
        d.line((x - 1, 8), (x + 1, 8))
        arc = [(x + 1 - 0.125 * i, 8.5 + 0.3 * (1 - 0.125 * i) ** 2) for i in range(17)]
        d.line(*arc[:9])
        d.line(*arc[8:])
        d.line((x, 8.5), (x, 9))
        d.line((x, 9), (x, 13))
        d.text(x + 1.3, 8.6, f"C{k + 1}", size=0.5)
    d.line((10, 4), (28, 4))
    d.line((10, 13), (28, 13))
    for y in range(18, 36):                                    # the rest of the sheet, on the grid
        for x in range(4, 50):
            d.line((x, y), (x + 1, y))
        d.line((4, y), (4, y + 1))
    c = _circuit_from(d, tmp_path)
    caps = [p for p in c.parts if p.ref.startswith("C")]
    assert len(caps) == 4 and all(len(p.pins) == 2 for p in caps)
    nets = recognise.netlist([c], {id(p): p.ref for p in c.parts})
    assert sorted(len(pins) for pins in nets.values() if len(pins) > 1) == [4, 4]


@pytest.mark.parametrize("text,name", [("DATA[0:31]", "DATA[0..31]"), ("DB[15..0]", "DB[0..15]"), ("A(0..7)", "A[0..7]"),
                                       ("D0", None), ("X[3]", None), ("R[4:4]", None)])
def test_bus_names_as_kicad_writes_them(text, name):
    assert recognise.bus_name(text) == name


def test_a_port_may_be_called_like_a_designator(tmp_path):
    """Among ports of one shape, DQM0 beside one is a net's name; the wire reaches a port that is off the grid."""
    d = regulator()
    for k, name in enumerate(("CLK", "RAS", "CAS", "DQM0")):
        y, x = 5 + 5 * k, 50.4 if name == "RAS" else 50
        d.wire((40, y), (45, y))
        d.line((45, y), (x, y))
        d.line((x, y), (x + 1, y - 1), (x + 4, y - 1), (x + 4, y + 1), (x + 1, y + 1), close=True)
        d.text(x + 4.6, y + 0.3, name)
    c = _circuit_from(d, tmp_path)
    ports = {n.name: n.at for n in c.names if n.name in ("CLK", "RAS", "CAS", "DQM0")}
    assert len(ports) == 4 and not any(p.ref == "DQM0" for p in c.parts)
    assert all(any(at in w for w in c.wires) for at in ports.values())
    assert max(at[0] for at in ports.values()) - min(at[0] for at in ports.values()) < 0.1


def test_a_supply_with_a_number_is_no_designator_and_a_title_block_names_no_net(tmp_path):
    d = regulator()
    d.wire((50, 8), (50, 12))
    d.rect(49.5, 7, 50.5, 8)
    d.text(48.5, 6.7, "VDD33")
    d.wire((40, 20), (50, 20))
    d.text(42, 19.8, "TITLE:")
    c = _circuit_from(d, tmp_path)
    assert "VDD33" in {n.name for n in c.names} and not any(p.ref == "VDD33" for p in c.parts)
    assert "TITLE:" not in {n.name for n in c.names}


def black_bus(one_stroke: bool = False) -> Drawing:
    """`one_stroke`: each entry printed together with its wire, its last point twice."""
    d = regulator()
    d.line((50, 3), (50, 20), width=0.3)
    d.text(50.3, 3.5, "DATA[0:3]")
    for k in range(4):
        if one_stroke:
            d.line((50, 5 + 3 * k), (51, 6 + 3 * k), (56, 6 + 3 * k), (56, 6 + 3 * k))
        else:
            d.line((51, 6 + 3 * k), (56, 6 + 3 * k))
            d.line((50, 5 + 3 * k), (51, 6 + 3 * k))
        d.text(52, 5.8 + 3 * k, f"DATA{k}")
    return d


@pytest.mark.parametrize("one_stroke", [False, True])
def test_a_bus_in_a_black_drawing_keeps_its_name_and_entries(tmp_path, one_stroke):
    c = _circuit_from(black_bus(one_stroke), tmp_path)
    assert [n for n, *_ in c.bus_names] == ["DATA[0..3]"]
    assert len(c.buses) == 1 and len(c.bus_entries) == 4
    assert {n.name for n in c.names} >= {"DATA0", "DATA1", "DATA2", "DATA3"} and not any("[" in n.name for n in c.names)


@pytest.mark.slow  # kicad-cli runs: run with -m slow
def test_a_bus_is_one_in_kicad_too(install, tmp_path):
    from kicad_mcp.pdf import importer
    p = tmp_path / "bus.pdf"
    p.write_bytes(black_bus().pdf())
    report = importer.convert(install, p, tmp_path / "out")
    assert report["aligned"], report["netlist_check"]
    sheet = (tmp_path / "out" / "bus.kicad_sch").read_text(encoding="utf-8")
    assert "DATA[0..3]" in sheet and sheet.count("(bus_entry") == 4 and "(bus\n" in sheet.replace("(bus (", "(bus\n(")
    assert not any(v["type"].startswith("bus_") or v["type"] == "net_not_bus_member" for v in report["erc"]["by_type"])


def test_the_colour_of_values_tells_them_from_net_names():
    blue, red = (0, 0, 0.5), (0.5, 0, 0)
    def text(s, color):  # noqa: E306
        t = reader.Text(s, 1, 1, 0, 1, 2)
        t.color = color
        return t
    refs = [text(f"R{k}", blue) for k in range(1, 7)]
    assert _bare([*refs, text("GND", red), text("VCC", red)])._field_paint() == blue
    assert _bare([*refs, text("GND", blue), text("VCC", blue)])._field_paint() is None


def test_rows_of_a_connector_get_their_units_letter():
    from kicad_mcp.pdf.to_kicad import UNIT, pins_apart
    c = recognise.Circuit(reader.Page(1, 200, 200), 1)
    for unit in range(2):
        c.parts.append(recognise.Part([], [recognise.Pin((unit * 50, 5 * n), (unit * 50 + 1, 5 * n), str(n)) for n in range(1, 5)]))
    refs = {id(p): f"X2{UNIT}{k + 1}" for k, p in enumerate(c.parts)}
    changed = pins_apart([c], refs, {"X2": c.parts}, None)
    assert changed[0]["part"] == "X2" and changed[0]["numbers"] == ["1", "2", "3", "4"]
    assert [[q.number for q in p.pins] for p in c.parts] == [["A1", "A2", "A3", "A4"], ["B1", "B2", "B3", "B4"]]


def test_a_frame_round_a_group_of_parts_leaves_them_their_pins(tmp_path):
    d = with_a_diode()
    d.rect(5, 2.5, 38, 23.4)
    c = _circuit_from(d, tmp_path)
    assert {p.ref: len(p.pins) for p in c.parts if p.ref} == {"D1": 2, "R1": 2, "R2": 2}


def test_a_lead_that_just_passes_a_plate_is_still_a_pin():
    a = recognise._Recogniser(reader.Page(1, 100, 100))
    a.g, a.x0, a.y0, a.wire_color = 1, 0, 0, (0, 1, 0)
    a.out = recognise.Circuit(a.page, 1)
    a.dots, a.ladders, a.leads = set(), [], []
    a.art = [reader.Stroke([(x, -1), (x, 1)]) for x in (3.5, 4.1)]
    a.cond = [((-2, 0), (0, 0), True), ((0, 0), (3, 0), False), ((3, 0), (3.52, 0), False)]    # the last ends beyond
    a.pins_by_colour()
    assert a.pins == [((0, 0), (3.52, 0))]


def test_a_line_is_as_wide_as_the_scale_it_is_painted_at(tmp_path):
    """Altium sets the width first and the scale after it; others the other way round."""
    d = Drawing()
    d.ops += ["q 5 w .1 0 0 .1 0 0 cm 100 100 m 900 100 l S Q", "q .1 0 0 .1 0 0 cm 5 w 100 300 m 900 300 l S Q"]
    (tmp_path / "w.pdf").write_bytes(d.pdf())
    (page,) = reader.read(tmp_path / "w.pdf")
    assert [s.width for s in page.strokes] == pytest.approx([0.5 * reader.PT] * 2)


def test_a_thick_supply_wire_is_no_bus(tmp_path):
    d = regulator()
    for x, ref in ((46, "R2"), (52, "R3")):
        d.dot(x, 20)
        d.wire((x, 20), (x, 22))
        _vres(d, x, 22, ref)
    d.line((44, 20), (54, 20), width=0.3)
    c = _circuit_from(d, tmp_path)
    assert not c.buses and frozenset({("R2", "1"), ("R3", "1")}) in joined(c)


def test_capacitors_one_above_another_keep_their_own_names(tmp_path):
    """Each name lies over its capacitor's lead, and the next capacitor's just under it."""
    d = regulator()
    for k in range(6):
        y = 20 + 2 * k
        d.line((44, y), (45.6, y)); d.line((45.6, y - 0.5), (45.6, y + 0.5))
        d.line((46.4, y - 0.5), (46.4, y + 0.5)); d.line((46.4, y), (48, y))
        d.wire((41, y), (44, y)); d.wire((48, y), (50, y))
        d.text(46.6, y - 0.2, f"C{140 + k}", size=0.8)
        d.text(46.6, y + 0.8, "33p", size=0.8)
    d.wire((50, 20), (50, 30))
    c = _circuit_from(d, tmp_path)
    rows = {p.ref: round((p.pins[0].at[1] - c.origin[1]) / c.grid) for p in c.parts if re.fullmatch(r"C14\d", p.ref)}
    assert sorted(rows) == [f"C{140 + k}" for k in range(6)]
    assert sorted(rows, key=rows.get) == sorted(rows)


def test_a_wire_in_pieces_crosses_one_printed_whole(tmp_path):
    d = Drawing()
    _hres(d, 2, 16, "R1"); _hres(d, 18, 16, "R2"); _vres(d, 14, 2, "R3"); _vres(d, 14, 22, "R4")
    d.line((10, 16), (18, 16)); d.line((14, 10), (14, 16)); d.line((14, 16), (14, 22))
    _hres(d, 30, 16, "R5"); _hres(d, 46, 16, "R6")
    d.wire((38, 16), (46, 16))
    assert joined(_circuit_from(d, tmp_path)) == {frozenset({("R1", "2"), ("R2", "1")}), frozenset({("R3", "2"), ("R4", "1")}),
                                                  frozenset({("R5", "2"), ("R6", "1")})}


def test_a_capacitor_between_supply_symbols_stays_whole(tmp_path):
    """Its plates are no supply bars, though names stand near enough to be theirs."""
    d = regulator()
    d.wire((44, 24), (44, 28)); d.wire((44, 26), (45, 26)); d.dot(44, 26)
    d.line((43.7, 24), (44.3, 24), (44, 23.2), close=True)
    d.text(43.2, 22.8, "+3V3")
    d.line((45, 26), (46.2, 26)); d.line((46.2, 25.1), (46.2, 26.9))
    d.line((46.7, 25.1), (46.7, 26.9)); d.line((46.7, 26), (48, 26))
    d.text(45.3, 24.8, "C109")
    d.wire((48, 26), (49, 26)); d.wire((49, 26), (49, 27))
    d.line((48, 27), (50, 27), (49, 28), close=True)
    d.text(48, 28.8, "GND")
    c = _circuit_from(d, tmp_path)
    cap = [p for p in c.parts if p.ref == "C109"]
    assert len(cap) == 1 and cap[0].kind == "C" and len(cap[0].pins) == 2
    nets = recognise.netlist([c], {id(p): p.ref for p in c.parts})
    assert not any("GND" in n and "3V3" in n for n in nets)


def test_a_mounting_hole_is_a_part_and_a_value_over_a_wire_no_label(tmp_path):
    d = regulator()
    d.dot(50, 5, r=0.01)
    d.rect(49, 3, 51, 5)
    d.line((50, 5), (50, 8))
    d.text(49.2, 6.8, "1", size=0.7)
    d.text(46.5, 4, "T1")
    d.text(51.4, 4.2, "HOLE")
    d.wire((50, 8), (56, 8))
    d.text(52, 7.8, "4.7K")
    c = _circuit_from(d, tmp_path)
    assert "T1" in {p.ref for p in c.parts} and not {"HOLE", "4.7K"} & {n.name for n in c.names}


def test_ports_stacked_line_by_line_share_their_sides(tmp_path):
    d = regulator()
    names = ("NWE", "NRAS", "NCAS")
    for k, name in enumerate(names):
        y = 20 + 2 * k
        d.wire((40, y), (46, y))
        d.line((46, y), (47, y - 1)); d.line((46, y), (47, y + 1))
        d.line((47, y - 1), (50, y - 1)); d.line((47, y + 1), (50, y + 1)); d.line((50, y - 1), (50, y + 1))
        d.text(52.6, y + 0.3, name)
    c = _circuit_from(d, tmp_path)
    rows = {n.name: round((n.at[1] - c.origin[1]) / c.grid) for n in c.names if n.name in names}
    assert sorted(rows, key=rows.get) == list(names)
    nets = recognise.netlist([c], {id(p): p.ref for p in c.parts})
    assert not any("/" in n for n in nets)


def off_the_grid(step: float) -> Drawing:
    """Chains of resistors in black only, each chain off the others' grid by a multiple of `step`."""
    d = Drawing()
    for row in range(9):
        off = step * (row % 5)
        y = 3 + 4 * row + off
        for k in range(3):
            _hres(d, 2 + 16 * k + off, y, f"R{10 * row + k + 1}")
            if k:
                d.line((2 + 16 * k - 8 + off, y), (2 + 16 * k + off, y))
        for i in range(4):                                     # pins side by side, a pitch apart: a connector's
            d.line((50 + off, y + i - 1), (53 + off, y + i - 1))
    return d


def test_parts_off_one_anothers_grid_are_read(tmp_path):
    c = _circuit_from(off_the_grid(0.2), tmp_path)
    assert joined(c) == {frozenset({(f"R{10 * row + k}", "2"), (f"R{10 * row + k + 1}", "1")}) for row in range(9) for k in (1, 2)}


def test_a_page_on_one_grid_is_left_as_it_is(tmp_path):
    from kicad_mcp.pdf.realign import realign
    (tmp_path / "one.pdf").write_bytes(off_the_grid(0).pdf())
    (page,) = reader.read(tmp_path / "one.pdf")
    pitch = G * reader.PT
    assert realign(page, (pitch, 0, 0)) is None and realign(page, (1.3 * pitch, 0, 0)) is not None


def test_capacitors_set_close_come_apart():
    a = _bare()
    row = [reader.Stroke([(x - 0.8, y), (x + 0.8, y), (x + 0.8, y + 0.2), (x - 0.8, y + 0.2), (x - 0.8, y)])
           for x in (0, 2, 4) for y in (0, 0.4)]
    a.cond = [((x, y), (x, y + d), False) for x in (0, 2, 4) for y, d in ((0, -2), (0.6, 2))]
    a.leads, a.pins = [], []
    assert [len(b) for b in a._copies(row)] == [2, 2, 2]
    around = reader.Stroke([(-2, -1), (6, -1), (6, 2), (-2, 2), (-2, -1)])
    assert len(a._copies([*row, around])) == 1                 # in one outline: a network


def test_a_table_is_no_part():
    a = _bare()
    rules = [reader.Stroke([(0, y), (20, y)]) for y in range(6)]
    assert a._table(recognise.Part(rules, []))
    assert not a._table(recognise.Part([reader.Stroke([(0, 0), (20, 0), (20, 9), (0, 9), (0, 0)])], []))


def test_a_gate_may_have_its_letter_after_a_dash():
    from kicad_mcp.pdf.to_kicad import kicad_ref
    assert recognise.REF.fullmatch("U8-C") and recognise.REF.fullmatch("U8C") and not recognise.REF.fullmatch("U8-12")
    assert kicad_ref("U8-C") == kicad_ref("U8C") == ("U8", 3)


def test_an_arrow_nothing_leads_to_is_a_drawing():
    a = _bare()
    arrow = reader.Stroke([(0, 0), (1, 1), (0, 2)])
    a.bodies = [recognise.Part([arrow], [recognise.Pin((0, 0), (0, 0)), recognise.Pin((0, 2), (0, 2))])]
    a.wires, a.dots, a.frames = [((0, 0), (0, 2))], set(), []
    a.finish()
    assert not a.out.parts and arrow in a.out.graphics and not a.out.wires
