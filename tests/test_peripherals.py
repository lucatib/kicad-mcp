import pytest

from kicad_mcp import peripherals, server as s

CODE = """
#define PIN_LED 4
#define PIN_BUTTON 5
#define PIN_POT 6
#define PIN_SDA 8
#define PIN_SCL 9
#define PIN_CLIMATE 7
DHT climate(PIN_CLIMATE, DHT22);
void setup() {
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  Wire.begin(PIN_SDA, PIN_SCL);
}
void loop() {
  int value = analogRead(PIN_POT);
}
"""


@pytest.mark.requires_kicad
def test_external(tmp_path):
    path = str(tmp_path / "external.kicad_sch")
    result = s.create_firmware_schematic(path, "RF_Module:ESP32-S3-MINI-1", CODE)
    assert len(result.get("external", [])) == 9, result
    assert "error" in s.create_firmware_schematic(path, "RF_Module:ESP32-S3-MINI-1", CODE)
    for target in ("esp32", "micropython"):
        program = s.generate_peripheral_firmware(path, target=target)
        assert "content" in program, program
        assert {d["kind"]: d["gpio"] for d in program["devices"]} == dict(
            led=4, button=5, pot=6, sda=8, scl=9, dht22=7), program
        code = program["content"]
        if target == "micropython":
            compile(code, "main.py", "exec")
            assert "bus.scan()" in code
            assert "gpio7.measure()" in code
        else:
            assert "Wire.begin(PIN_SDA, PIN_SCL)" in code
            assert "digitalRead(PIN_BUTTON)" in code
            assert "analogRead(PIN_POT)" in code
            assert "gpio7.readTemperature()" in code
        assert len(peripherals.infer(code)["parts"]) == 9


def test_no_guess():
    plan = peripherals.infer("#define PIN_LED 5\n// pinMode(PIN_LED, OUTPUT);")
    assert plan["unresolved"] == ["LED"] and not plan["parts"]


def test_active_low_and_shared_nets():
    def node(ref, pin):
        return dict(reference=ref, pin=pin, function="GPIO4")

    data = dict(components=[dict(reference=r, library="Device", part=p)
                            for r, p in [("U1", "MCU"), ("D1", "LED"), ("R1", "R")]],
                nets=[dict(name="/LED", nodes=[node("U1", "1"), node("D1", "1")]),
                      dict(name="/MID", nodes=[node("D1", "2"), node("R1", "1")]),
                      dict(name="+3V3", nodes=[node("R1", "2")])])
    assert not peripherals.detect(data, "U1")[0][0]["active_high"]
    data["nets"][0]["nodes"].append(node("J1", "1"))
    assert peripherals.detect(data, "U1") == ([], ["/LED"])


def test_separate_buses():
    data = dict(components=[dict(reference="U1", library="Device", part="MCU")],
                nets=[dict(name=name, nodes=[dict(reference="U1", pin=str(i), function=f"IO{i}"),
                                            dict(reference=f"J{i}", pin="1")])
                      for i, name in enumerate(["/SDA", "/SCL"])])
    assert not peripherals.detect(data, "U1")[0]
