"""explain_circuit on a hand-written netlist: a 12 V CAN sensor node.

J1 brings +12V, GND and CAN in; F1 and the TVS D2 guard +12V; the buck U1
(feedback divider R8/R9, inductor L1) makes +5V, the LDO U4 +3V3. The STM32
U2 has decoupling C3, crystal Y1 with C4/C5, a status LED D1 through R1, a
divider R4/R5 measuring +12V, an RC filter R6/C6 on an analogue input, and
drives the MOSFET Q1 through R7. The sensor U3 sits on I2C with pull-ups
R2/R3; U5 is the CAN transceiver.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from kicad_mcp import circuit, explain

P = ("~", "passive")
_PARTS = [
    # ref, value, lib, part, description, {pin: (name, type)}
    ("J1", "Conn_01x04", "Connector", "Conn_01x04", "Generic connector",
     {"1": ("Pin_1", "passive"), "2": ("Pin_2", "passive"), "3": ("Pin_3", "passive"), "4": ("Pin_4", "passive")}),
    ("F1", "500mA", "Device", "Polyfuse", "Resettable fuse", {"1": P, "2": P}),
    ("D2", "SMBJ15A", "Diode", "SMBJ15A", "TVS diode", {"1": ("K", "passive"), "2": ("A", "passive")}),
    ("U1", "MP1584", "Regulator_Switching", "MP1584", "Step-down converter",
     {"1": ("SW", "power_out"), "2": ("EN", "input"), "3": ("COMP", "passive"), "4": ("FB", "input"),
      "5": ("GND", "power_in"), "6": ("FREQ", "passive"), "7": ("VIN", "power_in"), "8": ("BST", "passive")}),
    ("L1", "10u", "Device", "L", "Inductor", {"1": P, "2": P}),
    ("R8", "100k", "Device", "R", "Resistor", {"1": P, "2": P}),
    ("R9", "19.1k", "Device", "R", "Resistor", {"1": P, "2": P}),
    ("C1", "10u", "Device", "C", "Capacitor", {"1": P, "2": P}),
    ("C2", "22u", "Device", "C", "Capacitor", {"1": P, "2": P}),
    ("U4", "AMS1117-3.3", "Regulator_Linear", "AMS1117-3.3", "1A Low Dropout regulator, fixed output 3.3V",
     {"1": ("GND", "power_in"), "2": ("VO", "power_out"), "3": ("VI", "power_in")}),
    ("C3", "100n", "Device", "C", "Capacitor", {"1": P, "2": P}),
    ("U2", "STM32F103C8Tx", "MCU_ST_STM32F1", "STM32F103C8Tx", "STMicroelectronics Arm Cortex-M3 MCU",
     {"1": ("VDD", "power_in"), "2": ("VSS", "power_in"), "3": ("PD0-OSC_IN", "input"),
      "4": ("PD1-OSC_OUT", "output"), "5": ("PA5", "bidirectional"), "6": ("PA0", "bidirectional"),
      "7": ("PA1", "bidirectional"), "8": ("PB6", "bidirectional"), "9": ("PB7", "bidirectional"),
      "10": ("PA8", "bidirectional"), "11": ("PA11", "bidirectional"), "12": ("PA12", "bidirectional")}),
    ("Y1", "8MHz", "Device", "Crystal", "Two pin crystal", {"1": ("1", "passive"), "2": ("2", "passive")}),
    ("C4", "20p", "Device", "C", "Capacitor", {"1": P, "2": P}),
    ("C5", "20p", "Device", "C", "Capacitor", {"1": P, "2": P}),
    ("D1", "LED", "Device", "LED", "Light emitting diode", {"1": ("K", "passive"), "2": ("A", "passive")}),
    ("R1", "1k", "Device", "R", "Resistor", {"1": P, "2": P}),
    ("R4", "30k", "Device", "R", "Resistor", {"1": P, "2": P}),
    ("R5", "10k", "Device", "R", "Resistor", {"1": P, "2": P}),
    ("R6", "1k", "Device", "R", "Resistor", {"1": P, "2": P}),
    ("C6", "100n", "Device", "C", "Capacitor", {"1": P, "2": P}),
    ("R7", "100", "Device", "R", "Resistor", {"1": P, "2": P}),
    ("Q1", "AO3400", "Transistor_FET", "AO3400A", "N-MOSFET",
     {"1": ("G", "input"), "2": ("S", "passive"), "3": ("D", "passive")}),
    ("U3", "BME280", "Sensor", "BME280", "Combined humidity and pressure sensor",
     {"1": ("VDD", "power_in"), "2": ("GND", "power_in"), "3": ("SDA", "bidirectional"), "4": ("SCL", "input")}),
    ("R2", "4k7", "Device", "R", "Resistor", {"1": P, "2": P}),
    ("R3", "4k7", "Device", "R", "Resistor", {"1": P, "2": P}),
    ("U5", "TJA1051T", "Interface_CAN_LIN", "TJA1051T", "High-Speed CAN Transceiver",
     {"1": ("TXD", "input"), "2": ("GND", "power_in"), "3": ("VCC", "power_in"), "4": ("RXD", "output"),
      "6": ("CANL", "bidirectional"), "7": ("CANH", "bidirectional")}),
]
_NETS = {
    "GND": [("J1", "2"), ("D2", "2"), ("U1", "5"), ("R9", "2"), ("C1", "2"), ("C2", "2"), ("U4", "1"),
            ("C3", "2"), ("U2", "2"), ("C4", "2"), ("C5", "2"), ("D1", "1"), ("R5", "2"), ("C6", "2"),
            ("Q1", "2"), ("U3", "2"), ("U5", "2")],
    "/VIN_RAW": [("J1", "1"), ("F1", "1")],
    "+12V": [("F1", "2"), ("D2", "1"), ("U1", "7"), ("U1", "2"), ("C1", "1"), ("R4", "1")],
    "/SW": [("U1", "1"), ("L1", "1")],
    "+5V": [("L1", "2"), ("R8", "1"), ("C2", "1"), ("U4", "3"), ("U5", "3")],
    "/FB": [("U1", "4"), ("R8", "2"), ("R9", "1")],
    "+3V3": [("U4", "2"), ("C3", "1"), ("U2", "1"), ("U3", "1"), ("R2", "1"), ("R3", "1")],
    "/OSC_IN": [("U2", "3"), ("Y1", "1"), ("C4", "1")],
    "/OSC_OUT": [("U2", "4"), ("Y1", "2"), ("C5", "1")],
    "/LED": [("U2", "5"), ("R1", "1")],
    "/LED_A": [("R1", "2"), ("D1", "2")],
    "/VSENSE": [("R4", "2"), ("R5", "1"), ("U2", "6")],
    "/AIN_RAW": [("J1", "4"), ("R6", "1")],
    "/AIN": [("R6", "2"), ("C6", "1"), ("U2", "7")],
    "/SCL": [("U2", "8"), ("U3", "4"), ("R2", "2")],
    "/SDA": [("U2", "9"), ("U3", "3"), ("R3", "2")],
    "/GATE_MCU": [("U2", "10"), ("R7", "1")],
    "/GATE": [("R7", "2"), ("Q1", "1")],
    "/LOAD": [("Q1", "3"), ("J1", "3")],
    "/CAN_TX": [("U2", "12"), ("U5", "1")],
    "/CAN_RX": [("U2", "11"), ("U5", "4")],
    "/CANH": [("U5", "7")],
    "/CANL": [("U5", "6")],
}


def _xml() -> str:
    comps, libparts = [], {}
    for ref, value, lib, part, desc, pins in _PARTS:
        comps.append(f'<comp ref="{ref}"><value>{value}</value><footprint>FP:{part}</footprint>'
                     f'<fields><field name="Description">{desc}</field></fields>'
                     f'<libsource lib="{lib}" part="{part}" description="{desc}"/>'
                     f'<sheetpath names="/" tstamps="/"/></comp>')
        pin_xml = "".join(f'<pin num="{n}" name="{nm}" type="{t}"/>' for n, (nm, t) in pins.items())
        libparts[(lib, part)] = (f'<libpart lib="{lib}" part="{part}"><description>{desc}</description>'
                                 f'<pins>{pin_xml}</pins></libpart>')
    types = {(ref, n): t for ref, _, _, _, _, pins in _PARTS for n, (_, t) in pins.items()}
    names = {(ref, n): nm for ref, _, _, _, _, pins in _PARTS for n, (nm, _) in pins.items()}
    nets = []
    for code, (name, nodes) in enumerate(_NETS.items(), 1):
        node_xml = "".join(f'<node ref="{r}" pin="{p}" pinfunction="{names[(r, p)]}" '
                           f'pintype="{types[(r, p)]}"/>' for r, p in nodes)
        nets.append(f'<net code="{code}" name="{name}" class="Default">{node_xml}</net>')
    return (f'<export version="E"><components>{"".join(comps)}</components>'
            f'<libparts>{"".join(libparts.values())}</libparts><nets>{"".join(nets)}</nets></export>')


@pytest.fixture
def out(tmp_path: Path) -> dict:
    p = tmp_path / "n.xml"
    p.write_text(_xml(), encoding="utf-8")
    return explain.explain(circuit.Circuit.from_xml(p))


def _block(out, kind, ref):
    found = [b for b in out["blocks"] if b["kind"] == kind and ref in b["parts"]]
    assert found, (kind, ref, [(b["kind"], b["parts"]) for b in out["blocks"]])
    return found[0]


def test_rails_know_their_source_voltage_and_loads(out):
    rails = {r["net"]: r for r in out["rails"]}
    assert rails["+3V3"]["volts"] == pytest.approx(3.3)
    assert rails["+3V3"]["sources"] == ["U4"]
    assert {"U2", "U3"} <= set(rails["+3V3"]["loads"])
    assert rails["+5V"]["sources"] == ["U1"]
    assert rails["+3V3"]["decoupling"] == ["C3"]
    assert "GND" not in rails


def test_regulators(out):
    buck = _block(out, "regulator", "U1")
    assert buck["values"]["input"] == "+12V" and buck["values"]["output"] == "+5V"
    assert {"L1", "R8", "R9"} <= set(buck["parts"])
    assert buck["values"]["feedback_gain"] == pytest.approx(1 + 100 / 19.1, rel=1e-3)
    ldo = _block(out, "regulator", "U4")
    assert ldo["values"]["input"] == "+5V" and ldo["values"]["output"] == "+3V3"
    assert "+5V" in ldo["text"] and "+3V3" in ldo["text"]


def test_crystal_led_divider_filter(out):
    xtal = _block(out, "crystal", "Y1")
    assert {"C4", "C5"} <= set(xtal["parts"]) and xtal["values"]["clocks"] == "U2"
    led = _block(out, "led", "D1")
    assert "R1" in led["parts"] and "U2" in led["text"]
    div = _block(out, "divider", "R4")
    assert div["values"]["ratio"] == pytest.approx(0.25)
    assert div["values"]["volts"] == pytest.approx(3.0)
    rc = _block(out, "filter", "R6")
    assert rc["values"]["cutoff_hz"] == pytest.approx(1 / (2 * 3.14159265 * 1e3 * 1e-7), rel=1e-3)


def test_pullups_bus_switch_protection(out):
    for ref, net in (("R2", "/SCL"), ("R3", "/SDA")):
        assert net in _block(out, "pull-up", ref)["nets"]
    buses = {b["kind"]: b for b in out["buses"]}
    assert set(buses["I2C"]["nets"]) == {"/SDA", "/SCL"}
    assert set(buses["I2C"]["devices"]) == {"U2", "U3"}
    assert {"/CANH", "/CANL"} <= set(buses["CAN"]["nets"])
    sw = _block(out, "switch", "Q1")
    assert sw["values"]["driven_by"] == "U2" and sw["values"]["switches"] == "/LOAD"
    assert "R7" in sw["parts"]
    prot = [b for b in out["blocks"] if b["kind"] == "protection"]
    assert {"F1", "D2"} <= {r for b in prot for r in b["parts"]}


def test_ics_and_coverage(out):
    mcu = _block(out, "microcontroller", "U2")
    assert "+3V3" in mcu["text"]
    assert _block(out, "interface", "U5")["values"]["bus"] == "CAN"
    assert _block(out, "connector", "J1")
    assert out["unexplained"] == []
    assert out["explanation"] and all(isinstance(line, str) for line in out["explanation"])
    assert out["interfaces"]  # bus nets, as before


def test_shunt_from_the_motor_netlist(tmp_path):
    import test_circuit
    p = tmp_path / "m.xml"
    p.write_text(test_circuit._xml(), encoding="utf-8")
    out = explain.explain(circuit.Circuit.from_xml(p))
    shunt = _block(out, "current sense", "R1")
    assert "U1" in shunt["parts"] and shunt["values"]["ohms"] == pytest.approx(0.01)


def test_tools_read_the_whole_hierarchy(tmp_path, monkeypatch):
    from kicad_mcp import server as s
    p = tmp_path / "n.xml"
    p.write_text(_xml(), encoding="utf-8")
    loaded = circuit.Circuit.from_xml(p)
    seen = []
    monkeypatch.setattr(s, "install", lambda: None)
    monkeypatch.setattr(circuit, "load", lambda install, path, variant=None: seen.append((path, variant)) or loaded)
    out = s.explain_circuit("board.kicad_sch", variant="lite")
    assert seen == [("board.kicad_sch", "lite")]
    assert out["explanation"] and out["rails"] and out["buses"]
    kinds = {b["kind"] for b in s.identify_circuit_blocks("board.kicad_sch")["blocks"]}
    assert {"regulator", "microcontroller", "crystal", "decoupling"} <= kinds


@pytest.mark.requires_kicad
def test_valve_amplifier_is_fully_explained():
    from kicad_mcp import server as s
    sch = Path(__file__).parent / "fixtures" / "amplikt88" / "amplikt88.kicad_sch"
    out = explain.explain(circuit.load(s.install(), sch))
    kinds = {b["kind"] for b in out["blocks"]}
    assert {"valve", "transformer", "rectifier", "filter", "potentiometer", "protection"} <= kinds
    assert out["unexplained"] == []
    rails = {r["net"]: r for r in out["rails"]}
    assert rails["HEATER_A"]["sources"] == ["TR1"]
