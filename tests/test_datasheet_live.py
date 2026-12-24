"""read_datasheet on real datasheets of LCSC parts, one or more per kind and maker's layout.

Needs the network, so it runs only when asked for: KICAD_MCP_LIVE_TESTS=1 pytest tests/test_datasheet_live.py
"""

from __future__ import annotations

import os

import pytest

from kicad_mcp import server

pytestmark = pytest.mark.skipif(os.environ.get("KICAD_MCP_LIVE_TESTS") != "1", reason="KICAD_MCP_LIVE_TESTS=1 runs it")


#: LCSC number, page, what one line of it says (spaces aside), as read by eye on the page
CASES = {
    "MOSFET Infineon": ("C534356", 4, "RDS(on)-4.75.9mΩVGS=10V,ID=50A"),
    "MOSFET AOS": ("C15127", 1, "RDS(ON)(atVGS=-10V)<50mΩ"),
    "MOSFET AOS, conditions": ("C15127", 2, "VGS=-4.5V,ID=-3.5A4760mΩ"),
    "MOSFET ALLPOWER": ("C5443733", 2, "VGS=4.5V,ID=25A-1.61.8"),
    "MOSFET Vishay": ("C142539", 2, "VGS=-10V,ID=-15A0.00970.0117"),
    "MOSFET JCET": ("C8545", 2, "VGS=10V,ID=500mA0.95"),
    "BJT 2 columns": ("C2150", 1, "ICEOVCE=20V,IE=00.1μA"),
    "BJT, subscripts": ("C20526", 1, "VCE(sat)IC=50mA,IB=5mA0.3V"),
    "LDO": ("C6186", 3, "AMS1117-5.0VIN=6.5V,0≤IOUT≤0.8A520mV"),
    "resistor": ("C25741", 2, "D=±0.5%F=±1%G=±2%J=±5%"),
    "inductor, over 10 MB": ("C167216", 14, "FXL0630-1R0-M1.07.413.515.0"),
}


def _said(result) -> str:
    assert "error" not in result, result
    return "".join("\n".join(p["text"] for p in result["text"]).replace("µ", "μ").split(" "))


@pytest.mark.parametrize("code, page, line", CASES.values(), ids=CASES)
def test_a_line_reads_as_printed(code, page, line):
    assert line in _said(server.read_datasheet(code, pages=[page]))


@pytest.mark.parametrize("code, found", [("C534356", True), ("C2150", True), ("C7950", True), ("C53896869", True),
                                         ("C12891", False), ("C25741", False), ("C20608765", None)])
def test_the_mpn_is_reported(code, found):
    out = server.read_datasheet(code, pages=[1])
    assert out["mpn"]["found"] is found and (found or out["warnings"])


def test_a_scan_is_drawn():
    pytest.importorskip("pypdfium2")
    out, picture = server.read_datasheet("C20608765", render=[1])
    assert "scan" in out["warnings"][0] and len(picture.data) > 50_000
