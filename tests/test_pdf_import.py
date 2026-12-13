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


class Drawing:
    """A minimal vector PDF: strokes, filled dots and Helvetica text, in grid units (y down)."""

    def __init__(self):
        self.ops: list[str] = []

    @staticmethod
    def _p(x, y):
        return f"{x * G:.3f} {H - y * G:.3f}"

    def line(self, *pts, close=False):
        path = f"{self._p(*pts[0])} m " + " ".join(f"{self._p(*p)} l" for p in pts[1:])
        self.ops.append(path + (" h" if close else "") + " S")

    def wire(self, a, b):
        """A wire as the short segments some programs print it in: many ends on the grid."""
        n = max(1, round(max(abs(b[0] - a[0]), abs(b[1] - a[1]))))
        for i in range(n):
            self.line((a[0] + (b[0] - a[0]) * i / n, a[1] + (b[1] - a[1]) * i / n),
                      (a[0] + (b[0] - a[0]) * (i + 1) / n, a[1] + (b[1] - a[1]) * (i + 1) / n))

    def rect(self, x0, y0, x1, y1):
        self.line((x0, y0), (x1, y0), (x1, y1), (x0, y1), close=True)

    def dot(self, x, y, r=0.3):
        k = 0.5523 * r
        pts = [(x + r, y), (x + r, y + k, x + k, y + r, x, y + r), (x - k, y + r, x - r, y + k, x - r, y),
               (x - r, y - k, x - k, y - r, x, y - r), (x + k, y - r, x + r, y - k, x + r, y)]
        path = f"{self._p(*pts[0])} m "
        for c in pts[1:]:
            path += f"{self._p(c[0], c[1])} {self._p(c[2], c[3])} {self._p(c[4], c[5])} c "
        self.ops.append(path + "h f")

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
    assert (out / "regulator.kicad_sch").is_file() and (out / "regulator.kicad_sym").is_file()
    assert report["components"] == 3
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
