"""find_parts and circuit_around on a hand-written netlist, and the hierarchy-wide listings.

The netlist is a motor current sense: a 10 mOhm shunt R1 under the low-side
MOSFET Q1, an INA181 U1 across it, an RC filter R2/C1 into the MCU's ADC pin,
and a 0R link R3. Ground and +3V3 join everything, as on a real board.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_mcp import circuit
from kicad_mcp.errors import ToolInputError

_PARTS = [
    # ref, value, lib, part, description, sheet, {pin: (name, type)}
    ("R1", "0R01", "Device", "R", "Resistor", "/Motori/", {"1": ("~", "passive"), "2": ("~", "passive")}),
    ("U1", "INA181A1", "Amplifier_Current", "INA181", "Bidirectional current sense amplifier", "/Motori/",
     {"1": ("OUT", "output"), "2": ("GND", "power_in"), "3": ("IN+", "input"), "4": ("IN-", "input"),
      "5": ("VS", "power_in"), "6": ("NC", "no_connect")}),
    ("Q1", "AO3400", "Transistor_FET", "AO3400A", "N-MOSFET", "/Motori/",
     {"1": ("G", "input"), "2": ("S", "passive"), "3": ("D", "passive")}),
    ("R2", "1k", "Device", "R", "Resistor", "/Motori/", {"1": ("~", "passive"), "2": ("~", "passive")}),
    ("C1", "100n", "Device", "C", "Unpolarized capacitor", "/Motori/", {"1": ("~", "passive"), "2": ("~", "passive")}),
    ("R3", "0R", "Device", "R", "Resistor", "/MCU/", {"1": ("~", "passive"), "2": ("~", "passive")}),
    ("U2", "ESP32-S3", "RF_Module", "ESP32-S3-MINI-1", "RF Module, ESP32-S3 SoC", "/MCU/",
     {"1": ("GND", "power_in"), "3": ("3V3", "power_in"), "8": ("IO4", "bidirectional"),
      "9": ("IO5", "bidirectional"), "10": ("IO6", "bidirectional")}),
]
_NETS = {
    "GND": [("R1", "2"), ("U1", "2"), ("U1", "4"), ("C1", "2"), ("U2", "1")],
    "+3V3": [("U1", "5"), ("U2", "3")],
    "/Motori/SHUNT_P": [("R1", "1"), ("U1", "3"), ("Q1", "2")],
    "/Motori/ISENSE": [("U1", "1"), ("R2", "1")],
    "/MCU/ADC_I": [("R2", "2"), ("C1", "1"), ("U2", "8")],
    "/Motori/GATE": [("Q1", "1"), ("U2", "9")],
    "/Motori/MOTOR_N": [("Q1", "3")],
    "/MCU/LINK_A": [("R3", "1"), ("U2", "10")],
    "/MCU/LINK_B": [("R3", "2")],
    "unconnected-(U1-NC-Pad6)": [("U1", "6")],
}


def _xml() -> str:
    comps, libparts = [], {}
    for ref, value, lib, part, desc, sheet, pins in _PARTS:
        comps.append(f'<comp ref="{ref}"><value>{value}</value><footprint>FP:{part}</footprint>'
                     f'<fields><field name="Description">{desc}</field></fields>'
                     f'<libsource lib="{lib}" part="{part}" description="{desc}"/>'
                     f'<property name="ki_keywords" value="{part.lower()}"/>'
                     f'<sheetpath names="{sheet}" tstamps="/"/></comp>')
        pin_xml = "".join(f'<pin num="{n}" name="{nm}" type="{t}"/>' for n, (nm, t) in pins.items())
        libparts[(lib, part)] = f'<libpart lib="{lib}" part="{part}"><description>{desc}</description><pins>{pin_xml}</pins></libpart>'
    nets = []
    for code, (name, nodes) in enumerate(_NETS.items(), 1):
        node_xml = "".join(f'<node ref="{r}" pin="{p}" pintype="passive"/>' for r, p in nodes)
        nets.append(f'<net code="{code}" name="{name}" class="Default">{node_xml}</net>')
    return (f'<export version="E"><components>{"".join(comps)}</components>'
            f'<libparts>{"".join(libparts.values())}</libparts><nets>{"".join(nets)}</nets></export>')


@pytest.fixture
def c(tmp_path: Path) -> circuit.Circuit:
    p = tmp_path / "n.xml"
    p.write_text(_xml(), encoding="utf-8")
    return circuit.Circuit.from_xml(p)


@pytest.mark.parametrize("text, value", [
    ("4K99", 4990.0), ("0R01", 0.01), ("10m", 0.01), ("R010", 0.01), ("100n", 1e-7), ("2.2u", 2.2e-6),
    ("1M", 1e6), ("1M 1%", 1e6), ("1k5", 1500.0), ("0R", 0.0), ("10", 10.0),
    ("PTC 500mA", None), ("ESP32-S3", None), ("", None),
])
def test_parse_value(text, value):
    got = circuit.parse_value(text)
    assert got == pytest.approx(value) if value is not None else got is None


@pytest.mark.parametrize("name, power", [
    ("GND", True), ("PGND", True), ("+3V3", True), ("+24V", True), ("/Motori/+24V", True), ("3V3", True),
    ("-12V", True), ("VCC_3V3", True), ("VBUS", True),
    ("VBUS_SENSE", False), ("24V_EN", False), ("/Motori/ISENSE", False), ("/Motori/SHUNT_P", False),
])
def test_power_net_names(name, power):
    assert circuit.is_power(circuit.Net(name, "", [])) is power


class TestFindParts:
    def test_low_ohm_resistors_are_the_shunts_not_the_links(self, c):
        out = circuit.find_parts(c, reference="R*", max_value=0.1, min_value=1e-4)
        assert [p["reference"] for p in out["parts"]] == ["R1"]
        assert out["parts"][0]["nets"] == {"1": "/Motori/SHUNT_P", "2": "GND"}

    def test_terms_match_the_description_and_rank_by_hits(self, c):
        out = circuit.find_parts(c, query="current sense amplifier")
        assert out["parts"][0]["reference"] == "U1"
        assert "description" in out["parts"][0]["matched"]

    def test_glob_term_and_sheet_filter(self, c):
        assert [p["reference"] for p in circuit.find_parts(c, query="INA*")["parts"]] == ["U1"]
        assert {p["reference"] for p in circuit.find_parts(c, sheet="MCU")["parts"]} == {"R3", "U2"}

    def test_parts_on_a_net(self, c):
        out = circuit.find_parts(c, net="ADC_I")
        assert {p["reference"] for p in out["parts"]} == {"R2", "C1", "U2"}

    def test_nothing_found_says_how_to_search(self, c):
        out = circuit.find_parts(c, query="shunt")
        assert out["count"] == 0 and "max_value" in out["notes"][0]

    def test_free_pin_is_not_a_net(self, c):
        nets = circuit.find_parts(c, reference="U1")["parts"][0]["nets"]
        assert "6" not in nets


class TestCircuitAround:
    def test_one_hop_from_the_shunt_stops_at_ground(self, c):
        out = circuit.circuit_around(c, reference="R1")
        assert [p["reference"] for p in out["parts"]] == ["R1", "Q1", "U1"]
        assert [n["name"] for n in out["nets"]] == ["/Motori/SHUNT_P"]
        boundary = {b["net"]: b["why"] for b in out["boundary"]}
        assert boundary["GND"] == "power" and boundary["+3V3"] == "power"
        assert boundary["/Motori/ISENSE"] == "beyond hops"
        assert "U2" not in {p["reference"] for p in out["parts"]}

    def test_hops_follow_the_signal_to_the_adc(self, c):
        two = {p["reference"]: p["hop"] for p in circuit.circuit_around(c, reference="R1", hops=2)["parts"]}
        assert two["R2"] == 2 and "C1" not in two
        three = {p["reference"]: p["hop"] for p in circuit.circuit_around(c, reference="R1", hops=3)["parts"]}
        assert three["C1"] == 3 and three["U2"] == 2  # U2 is on GATE, which Q1 brings in at hop 2

    def test_center_lists_every_pin_and_marks_free_ones(self, c):
        out = circuit.circuit_around(c, reference="U1")
        pins = {p["pin"]: p for p in out["parts"][0]["pins"]}
        assert pins["3"]["name"] == "IN+" and pins["3"]["net"] == "/Motori/SHUNT_P"
        assert pins["6"]["net"] == "(unconnected)"

    def test_net_pins_read_like_a_schematic(self, c):
        out = circuit.circuit_around(c, reference="R1")
        assert "U1.3 (IN+) INA181A1" in out["nets"][0]["pins"]

    def test_by_net_name_resolves_the_last_part(self, c):
        out = circuit.circuit_around(c, net="ADC_I")
        assert out["center"] == "/MCU/ADC_I"
        assert {p["reference"] for p in out["parts"]} == {"R2", "C1", "U2"}

    def test_asking_for_ground_walks_ground(self, c):
        out = circuit.circuit_around(c, net="GND")
        assert {p["reference"] for p in out["parts"]} == {"R1", "U1", "C1", "U2"}

    def test_wide_nets_are_a_boundary(self, c):
        out = circuit.circuit_around(c, reference="R2", hops=2, max_fanout=2)
        assert {b["net"]: b["why"] for b in out["boundary"]}["/MCU/ADC_I"] == "wide"

    def test_unknown_part_suggests_its_neighbours(self, c):
        with pytest.raises(ToolInputError) as e:
            circuit.circuit_around(c, reference="R9")
        assert "R1" in e.value.as_dict()["remedy"]

    def test_ambiguous_net(self, c):
        c.nets["/Other/ISENSE"] = circuit.Net("/Other/ISENSE", "", [])
        with pytest.raises(ToolInputError, match="matches 2 nets"):
            circuit.circuit_around(c, net="ISENSE")


# --- through kicad-cli, on real files ----------------------------------------------

@pytest.mark.requires_kicad
def test_find_parts_on_the_example_project():
    from kicad_mcp import server
    path = str(Path(__file__).parents[1] / "examples" / "esp32_s3_pinout.kicad_sch")
    out = server.find_parts(path, query="esp32")
    assert out["parts"][0]["reference"] == "U1"
    around = server.circuit_around(path, reference="U1")
    assert {b["net"] for b in around["boundary"]} >= {"GND", "+3V3"}


@pytest.mark.requires_kicad
def test_symbols_and_netlist_cover_every_sheet(tmp_path):
    from test_hierarchy import RES, _edit, _project

    from kicad_mcp import server
    from kicad_mcp.discovery import find_install
    from kicad_mcp.symbols import SymbolIndex
    root, sub, sheets, _ = _project(tmp_path, uses=2)
    _edit(sub, lambda e: e.place_symbol(SymbolIndex(find_install()), RES, {}))

    listed = server.list_schematic_symbols(str(root))
    assert listed["count"] == 2
    assert {s["sheet"] for s in listed["items"]} == {"/S0/", "/S1/"}
    assert len({s["reference"] for s in listed["items"]}) == 2  # one reference per use
    assert server.list_schematic_symbols(str(root), hierarchy=False)["count"] == 0

    netlist = server.schematic_netlist(str(root), reference="R*", limit=1)
    assert netlist["component_count"] == 2 and len(netlist["components"]) == 1 and netlist["truncated"]
    assert not root.with_suffix(".net.xml").exists()  # exported to a temporary folder


def test_netlist_cache_sees_sheets_in_other_folders(tmp_path):
    """Editing a sub-sheet in a folder of its own, or outside the project, changes the cache key."""
    proj, common = tmp_path / "proj", tmp_path / "common"
    (proj / "sheets").mkdir(parents=True)
    common.mkdir()
    root = proj / "top.kicad_sch"
    root.write_text('(kicad_sch (sheet (property "Sheetname" "A") (property "Sheetfile" "sheets/a.kicad_sch"))'
                    ' (sheet (property "Sheetname" "B") (property "Sheetfile" "../common/b.kicad_sch")))')
    a = proj / "sheets" / "a.kicad_sch"
    a.write_text('(kicad_sch (sheet (property "Sheetfile" "c.kicad_sch")))')
    c = proj / "sheets" / "c.kicad_sch"
    c.write_text("(kicad_sch)")
    b = common / "b.kicad_sch"
    b.write_text("(kicad_sch)")
    before = circuit._stamp(root.resolve())
    assert {Path(p).name for p, _ in before} == {"top.kicad_sch", "a.kicad_sch", "b.kicad_sch", "c.kicad_sch"}
    for sheet in (c, b):
        stamp = circuit._stamp(root.resolve())
        sheet.write_text("(kicad_sch (wire))")
        assert circuit._stamp(root.resolve()) != stamp
