"""check_datasheet_pins: pin tables read from datasheet PDFs, compared with symbols and footprints.

The PDFs here are written by hand, laid out as real datasheets lay out their
pin tables: a Winbond-style one-package table (names wrapped over two lines,
footnote marks) and an ST-style table with one number column per package,
the package names printed rotated above them.
"""

from __future__ import annotations

import math
from pathlib import Path

import pytest

from project_fixture import _demo_template, demo  # noqa: F401 - fixtures

from kicad_mcp import access, datasheet
from kicad_mcp.errors import ToolInputError

MM = 72 / 25.4
H = 297 * MM


class Doc:
    """A minimal PDF of text only, Helvetica, positions in mm from the top left."""

    def __init__(self):
        self.pages: list[list[str]] = []
        self.page()

    def page(self):
        self.pages.append([])
        return self

    def text(self, x, y, s, size=8.0, angle=0):
        a = math.radians(angle)
        c, si = math.cos(a), math.sin(a)
        s = s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        self.pages[-1].append(
            f"BT /F1 {size:.1f} Tf {c:.4f} {si:.4f} {-si:.4f} {c:.4f} {x * MM:.2f} {H - y * MM:.2f} Tm ({s}) Tj ET")
        return self

    def row(self, y, cells: dict[float, str]):
        for x, s in cells.items():
            self.text(x, y, s)
        return self

    def write(self, path: Path) -> Path:
        n = len(self.pages)
        kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
        objs = [b"<< /Type /Catalog /Pages 2 0 R >>",
                f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode()]
        font = 3 + 2 * n
        for i, ops in enumerate(self.pages):
            stream = "\n".join(ops).encode()
            objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents {4 + 2 * i} 0 R "
                        f"/Resources << /Font << /F1 {font} 0 R >> >> >>".encode())
            objs.append(b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream")
        objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
        out = bytearray(b"%PDF-1.4\n")
        offsets = []
        for i, body in enumerate(objs, 1):
            offsets.append(len(out))
            out += f"{i} 0 obj\n".encode() + body + b"\nendobj\n"
        xref = len(out)
        out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
        out += b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
        out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
        path.write_bytes(bytes(out))
        return path


#: The SOIC-8 SPI flash pinout: number -> datasheet name.
FLASH = {"1": "/CS", "2": "DO (IO1)", "3": "/WP (IO2)", "4": "GND", "5": "DI (IO0)", "6": "CLK",
         "7": "/HOLD or /RESET (IO3)", "8": "VCC"}


def flash_doc(names: dict[str, str] = FLASH, caption: str = "Pin Description SOIC 208-mil") -> Doc:
    doc = Doc()
    doc.text(25, 30, "Serial NOR flash, 3 V, 32M-bit")
    doc.text(25, 110, caption, size=10)
    doc.row(118, {30: "PIN NO.", 54: "PIN NAME", 84: "I/O", 130: "FUNCTION"})
    y = 125.0
    for number, name in names.items():
        if number == "7":                       # wrapped over two lines, the number on the middle one
            doc.text(50, y - 1.5, "/HOLD or /RESET").text(59, y + 1.5, "(IO3)").text(156, y - 1.5, "(2)", size=5)
            doc.row(y, {36: number, 85: "I/O", 97: "Hold or Reset Input (Data Input Output 3)"})
        else:
            doc.row(y, {36: number, 56: name, 85: "I", 97: "Function of " + name.split()[0]})
        y += 6.5
    doc.text(25, y + 6, "Notes:").text(31, y + 11, "1.").text(37, y + 11, "IO0 and IO1 are used for Dual SPI.")
    return doc


def mcu_doc() -> Doc:
    """Two packages as two number columns; the second page continues the table."""
    doc = Doc()
    for page, rows in enumerate(([("1", "1", "PE2"), ("2", "2", "PE3"), ("-", "3", "PE4"), ("3", "4", "VBAT")],
                                 [("4", "5", "PC13"), ("5", "6", "VSS"), ("-", "7", "VDD"),
                                  ("6", "8", "PC14-OSC32_IN (OSC32_IN)")])):
        if page:
            doc.page()
        doc.text(74, 30, "Table 7. pin/ball definition" + (" (continued)" if page else ""))
        doc.text(30, 60, "LQFP48", angle=90).text(42, 60, "LQFP64", angle=90)
        doc.row(58, {60: "Pin name", 100: "Pin type", 130: "Alternate functions"})
        y = 68.0
        for a, b, name in rows:
            doc.row(y, {29: a, 41: b, 60: name, 101: "I/O", 130: "TIM1_CH1, SPI2_SCK, EVENTOUT"})
            doc.text(130, y + 3, "USART1_TX, FMC_D0")    # alternate functions wrap; the name does not
            y += 9
    return doc


# --- names ---------------------------------------------------------------


@pytest.mark.parametrize("symbol, sheet", [
    ("~{CS}", "/CS"), ("~{CS}", "CS#"), ("DO/IO_{1}", "DO (IO1)"), ("~{WP}/IO_{2}", "/WP (IO2)"),
    ("~{HOLD}/~{RESET}/IO_{3}", "/HOLD or /RESET (IO3)"), ("GND", "VSS"), ("VCC", "VDD"),
    ("NC", "N/C"), ("NC", "DNU"), ("EP", "Exposed pad"), ("PC14", "PC14-OSC32_IN (OSC32_IN)"),
    ("VREF+", "VREF+"),
])
def test_names_that_agree(symbol, sheet):
    assert datasheet.names_agree(symbol, sheet)


@pytest.mark.parametrize("symbol, sheet", [
    ("DO/IO_{1}", "DI (IO0)"), ("CLK", "GND"), ("VREF+", "VREF-"), ("PA1", "PA10"), ("VCC", "GND"),
])
def test_names_that_differ(symbol, sheet):
    assert not datasheet.names_agree(symbol, sheet)


# --- reading tables -------------------------------------------------------


def test_one_package_table_is_read(tmp_path):
    pinouts = datasheet.pinouts(flash_doc().write(tmp_path / "flash.pdf"))
    assert len(pinouts) == 1
    p = pinouts[0]
    assert "SOIC" in p.label
    assert p.pages == [1]
    assert {r.number: r.name for r in p.pins} == {**FLASH, "7": "/HOLD or /RESET (IO3)"}


def test_package_columns_and_continued_pages(tmp_path):
    pinouts = {p.label: p for p in datasheet.pinouts(mcu_doc().write(tmp_path / "mcu.pdf"))}
    assert set(pinouts) == {"LQFP48", "LQFP64"}
    small, big = pinouts["LQFP48"], pinouts["LQFP64"]
    assert big.pages == [1, 2]
    assert [(r.number, r.name) for r in big.pins][:3] == [("1", "PE2"), ("2", "PE3"), ("3", "PE4")]
    assert {r.number: r.name for r in big.pins}["8"] == "PC14-OSC32_IN (OSC32_IN)"
    assert "PE4" not in {r.name for r in small.pins}          # "-": not in that package
    assert len(small.pins) == 6 and len(big.pins) == 8


def test_text_that_is_no_pin_table_gives_none(tmp_path):
    doc = Doc().row(40, {20: "Name", 60: "Abbreviation", 100: "Definition"})
    for k, y in enumerate((50, 56, 62)):
        doc.row(y, {20: f"Term{k}", 60: "abc", 100: "something"})
    assert datasheet.pinouts(doc.write(tmp_path / "legend.pdf")) == []


def test_multi_number_cells_expand(tmp_path):
    doc = Doc().text(20, 30, "Pin Functions", size=10).row(40, {20: "NAME", 60: "NO.", 90: "DESCRIPTION"})
    for y, (name, nums) in zip((48, 54, 60, 66), (("VIN", "1"), ("GND", "2, 5"), ("EN", "3"), ("SW", "6-8"))):
        doc.row(y, {20: name, 60: nums, 90: "text"})
    p, = datasheet.pinouts(doc.write(tmp_path / "ti.pdf"))
    assert {r.number: r.name for r in p.pins} == {"1": "VIN", "2": "GND", "5": "GND", "3": "EN",
                                                  "6": "SW", "7": "SW", "8": "SW"}


# --- comparing ------------------------------------------------------------


def _pinout(names: dict[str, str], label="SOIC8"):
    return datasheet.Pinout(label, label, [1], [datasheet.Row(n, s) for n, s in names.items()])


SYMBOL = [("1", "~{CS}"), ("2", "DO/IO_{1}"), ("3", "~{WP}/IO_{2}"), ("4", "GND"), ("5", "DI/IO_{0}"),
          ("6", "CLK"), ("7", "~{HOLD}/~{RESET}/IO_{3}"), ("8", "VCC")]


def test_a_matching_symbol_and_footprint():
    out = datasheet.compare(SYMBOL, _pinout(FLASH), pads=[str(n) for n in range(1, 9)])
    assert out["verdict"] == "match"
    assert out["differences"] == []
    assert out["counts"]["matched"] == 8


def test_swapped_pins_are_named_as_such():
    symbol = [(n, {"5": "CLK", "6": "DI/IO_{0}"}.get(n, s)) for n, s in SYMBOL]
    out = datasheet.compare(symbol, _pinout(FLASH), pads=None)
    assert out["verdict"] == "differs"
    kinds = {d["pin"]: d for d in out["differences"]}
    assert kinds["5"]["issue"] == "swapped" and kinds["5"]["swapped_with"] == "6"
    assert kinds["6"]["issue"] == "swapped"


def test_missing_and_extra_pins_and_pads():
    symbol = [p for p in SYMBOL if p[0] != "8"] + [("9", "EP")]
    out = datasheet.compare(symbol, _pinout(FLASH), pads=["1", "2", "3", "4", "5", "6", "7"])
    issues = {(d["pin"], d["issue"]) for d in out["differences"]}
    assert ("8", "missing_in_symbol") in issues
    assert ("9", "not_in_datasheet") in issues
    assert ("8", "no_pad") in issues


def test_unconnected_pins_left_out_of_the_symbol_are_minor():
    names = {**FLASH, "9": "NC"}
    out = datasheet.compare(SYMBOL, _pinout(names), pads=None)
    assert out["verdict"] == "match"
    assert out["notes"] and "9" in out["notes"][0]


def test_the_pinout_is_chosen_by_package_then_agreement():
    soic = _pinout(FLASH, "SOIC8")
    wson = _pinout({**FLASH, "9": "EP"}, "WSON8")
    bga = _pinout({"B2": "CLK", "B3": "GND", "C2": "/CS"}, "TFBGA24")
    pick = datasheet.choose([bga, wson, soic], SYMBOL, footprint="Package_SO:SOIC-8_5.3x5.3mm_P1.27mm")
    assert pick is soic
    assert datasheet.choose([bga, soic, wson], SYMBOL, package="wson") is wson
    assert datasheet.choose([bga, soic], SYMBOL) is soic
    with pytest.raises(ToolInputError):
        datasheet.choose([bga, soic], SYMBOL, package="QFN")


# --- fetching ---------------------------------------------------------------


@pytest.mark.parametrize("url", ["http://127.0.0.1/x.pdf", "http://10.0.0.5/ds.pdf", "http://[::1]/a.pdf",
                                 "http://169.254.169.254/latest", "file:///etc/passwd", "ftp://example.com/a.pdf"])
def test_remote_clients_reach_only_public_addresses(monkeypatch, url):
    monkeypatch.setattr(access.POLICY, "local", False)
    with pytest.raises(ToolInputError):
        datasheet.check_url(url)


def test_a_local_client_may_fetch_from_its_own_network(monkeypatch):
    monkeypatch.setattr(access.POLICY, "local", True)
    datasheet.check_url("http://192.168.1.10/ds.pdf")
    with pytest.raises(ToolInputError):
        datasheet.check_url("file:///etc/passwd")


def test_a_page_that_is_not_a_pdf_is_refused(tmp_path):
    bad = tmp_path / "page.pdf"
    bad.write_text("<html>Datasheet</html>")
    with pytest.raises(ToolInputError):
        datasheet.pinouts(bad)


# --- the tool -----------------------------------------------------------------


@pytest.fixture(scope="module")
def install():
    from kicad_mcp.discovery import find_install
    try:
        return find_install()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"KiCad not installed: {exc}")


def test_tool_is_registered():
    import asyncio
    from kicad_mcp import server
    tools = {t.name: t for t in asyncio.run(server.mcp.list_tools())}
    assert tools["check_datasheet_pins"].annotations.read_only_hint is True


def test_library_symbol_against_its_datasheet(install, tmp_path):
    from kicad_mcp import server
    pdf = flash_doc().write(tmp_path / "w25q32.pdf")
    out = server.check_datasheet_pins(lib_id="Memory_Flash:W25Q32JVSS", datasheet=str(pdf),
                                      footprint="Package_SO:SOIC-8_5.3x5.3mm_P1.27mm")
    assert out["verdict"] == "match", out
    assert out["footprint"]["pad_count"] == 8

    swapped = flash_doc({**FLASH, "5": "CLK", "6": "DI (IO0)"}).write(tmp_path / "other.pdf")
    out = server.check_datasheet_pins(lib_id="Memory_Flash:W25Q32JVSS", datasheet=str(swapped))
    assert out["verdict"] == "differs"
    assert {d["issue"] for d in out["differences"]} == {"swapped"}


def test_placed_symbol_uses_its_own_fields(install, demo):
    """J1's Datasheet field names the PDF; its Footprint field gives the pads."""
    from kicad_mcp import server
    doc = Doc().text(20, 30, "Pin Description", size=10).row(40, {20: "Pin No.", 50: "Pin Name"})
    for y, n in zip((48, 54, 60), "123"):
        doc.row(y, {22: n, 50: f"Pin_{n}"})
    pdf = doc.write(demo / "header.pdf")
    sch = str(demo / "demo.kicad_sch")
    assert "error" not in server.set_symbol_fields(sch, "J1", {"Datasheet": str(pdf)})
    out = server.check_datasheet_pins(schematic=sch, reference="J1")
    assert out["verdict"] == "match", out
    assert out["symbol"]["reference"] == "J1"
    assert out["datasheet"]["source"] == "Datasheet field"
    assert out["footprint"]["lib_id"].endswith("PinHeader_1x03_P2.54mm_Vertical")
    assert out["notes"] == []          # a pin header has no package family to disagree with


def test_no_datasheet_anywhere_says_how_to_give_one(install):
    from kicad_mcp import server
    out = server.check_datasheet_pins(lib_id="Device:R")
    assert out["error"] == "ToolInputError"
    assert "datasheet" in out["remedy"]


def test_datasheet_outside_the_roots_is_refused(install, tmp_path, monkeypatch):
    from kicad_mcp import server
    pdf = flash_doc().write(tmp_path / "w25q32.pdf")
    inside = tmp_path / "project"
    inside.mkdir()
    monkeypatch.setattr(access.POLICY, "roots", [inside.resolve()])
    out = server.check_datasheet_pins(lib_id="Memory_Flash:W25Q32JVSS", datasheet=str(pdf))
    assert out["error"] == "PathOutsideRootsError"


# --- what real datasheets do (each of these once broke a reading) ---------------


def test_electrical_and_register_tables_are_not_pinouts(tmp_path):
    doc = Doc().text(20, 30, "Table 12. DC characteristics", size=10)
    doc.row(40, {20: "Symbol", 50: "Parameter", 100: "Min", 120: "Typ", 140: "Max"})
    for y in (48, 54, 60, 66):
        doc.row(y, {20: "VIH", 50: "Input high voltage", 100: "2", 120: "3", 140: "5"})
    doc.text(20, 120, "Table 6. Status Register-SR No.1", size=10).row(130, {18: "No.", 30: "Name", 53: "Description"})
    for y, bit in zip((138, 144, 150, 156), ("S7", "S6", "S5", "S4")):
        doc.row(y, {18: bit, 30: "BP" + bit[1], 53: "Block Protect Bit"})
    assert datasheet.pinouts(doc.write(tmp_path / "tables.pdf")) == []


def test_a_pinout_drawing_below_the_table_is_not_read_as_rows(tmp_path):
    doc = Doc().text(20, 40, "PINNING", size=10).row(50, {22: "SYMBOL", 53: "PIN", 90: "DESCRIPTION"})
    for y, (name, n) in zip((58, 63, 68), (("A0", "1"), ("A1", "2"), ("SDA", "3"))):
        doc.row(y, {19: name, 53: n, 91: "text"})
    doc.text(19, 73, "V").text(21.1, 73.6, "SS", size=5).row(73, {53: "4", 91: "ground"})
    for y in (100, 106, 112):                       # the drawing: pin numbers beside the body
        doc.row(y, {42: "P0", 48: str(y // 10), 70: "16", 75: "INT"})
    p, = datasheet.pinouts(doc.write(tmp_path / "pcf.pdf"))
    assert {r.number: r.name for r in p.pins} == {"1": "A0", "2": "A1", "3": "SDA", "4": "VSS"}


def test_wrapped_names_continued_tables_and_lone_pins(tmp_path):
    doc = Doc()
    doc.text(74, 30, "Table 7. pin/ball definition").text(42, 60, "LQFP64", angle=90)
    doc.row(58, {60: "Pin name", 100: "Pin type"})
    for y, n, name in ((68, "-", "PE2"), (77, "1", "VBAT"), (86, "-", "PE3")):
        doc.row(y, {41: n, 60: name, 101: "S"})
    doc.page().text(20, 20, "Pin descriptions").text(42, 60, "LQFP64", angle=90)
    doc.row(58, {60: "Pin name", 100: "Pin type"})
    doc.row(68, {41: "2", 60: "PC15-", 101: "I/O"}).text(60, 71, "OSC32_OUT")
    doc.row(77, {41: "3", 60: "VSS", 101: "S"}).row(86, {41: "4", 60: "VDD", 101: "S"})
    p, = datasheet.pinouts(doc.write(tmp_path / "st.pdf"))
    assert p.pages == [1, 2]
    assert p.caption == "Table 7. pin/ball definition"
    assert {r.number: r.name for r in p.pins} == {"1": "VBAT", "2": "PC15-OSC32_OUT", "3": "VSS", "4": "VDD"}


def test_a_table_with_names_but_no_numbers_is_no_pinout(tmp_path):
    doc = Doc().text(20, 30, "PIN DESCRIPTIONS", size=10).row(40, {29: "SYMBOL", 60: "TYPE", 127: "DESCRIPTION"})
    for y, name in zip((48, 56, 64, 72), ("CE#", "SCK", "Vcc", "GND")):
        doc.row(y, {30: name, 60: "INPUT", 81: "Chip Enable and more words"})
    assert datasheet.pinouts(doc.write(tmp_path / "issi.pdf")) == []
