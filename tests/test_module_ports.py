import pytest

from kicad_mcp import server as s, peripherals

CODE = """
#define PIN_SDA 8
#define PIN_SCL 9
#define PIN_SCK 12
#define PIN_MOSI 11
#define PIN_MISO 13
#define PIN_CS 10
#define PIN_RX 16
#define PIN_TX 17
#define PIN_RELAY 4
#define PIN_MOTOR_IN1 5
#define PIN_MOTOR_IN2 6
#define PIN_SERVO 7
Adafruit_SSD1306 display(128, 64, &Wire, -1);
Adafruit_SHT31 sht;
BH1750 lux;
Servo servo;
constexpr bool RELAY_ACTIVE_LOW = true;
void setup() {
    Wire.begin(PIN_SDA, PIN_SCL);
    display.begin(SSD1306_SWITCHCAPVCC, 0x3D);
    sht.begin(0x45);
    lux.begin(BH1750::CONTINUOUS_HIGH_RES_MODE, 0x23);
    Serial1.begin(9600, SERIAL_8N1, PIN_RX, PIN_TX);
    SPI.begin(PIN_SCK, PIN_MISO, PIN_MOSI, PIN_CS);
    pinMode(PIN_RELAY, OUTPUT);
    pinMode(PIN_MOTOR_IN1, OUTPUT);
    pinMode(PIN_MOTOR_IN2, OUTPUT);
    servo.attach(PIN_SERVO);
}
"""


def test_infer():
    plan = peripherals.infer(CODE)
    assert not plan["unresolved"]
    headers = {v: pins for lib, v, pins in plan["parts"] if lib.startswith("Connector")}
    assert set(headers) == {"SSD1306_0x3D", "SHT31_0x45", "BH1750_0x23", "UART_9600",
                            "SPI", "RELAY_LOW", "H_BRIDGE", "SERVO", "ACTUATOR_SUPPLY", "MOTOR_SUPPLY"}
    assert headers["SPI"]["4"] == "MISO"
    assert headers["UART_9600"]["2"] == "RX"


@pytest.mark.requires_kicad
def test_modules(tmp_path):
    path = str(tmp_path / "modules.kicad_sch")
    result = s.create_firmware_schematic(path, "RF_Module:ESP32-S3-MINI-1", CODE)
    assert "external" in result, result
    for target in ("esp32", "micropython"):
        program = s.generate_peripheral_firmware(path, target=target)
        assert "content" in program, program
        assert len(program["devices"]) == 12, program["skipped"]
        code = program["content"]
        if target == "micropython":
            compile(code, "main.py", "exec")
            assert "def set_motor" in code and "def spi_transfer" in code
        else:
            assert "setMotor(0);" in code and "setRelay(false);" in code
        assert sorted(peripherals.infer(code)["parts"], key=str) == sorted(peripherals.infer(CODE)["parts"], key=str)


def test_micropython_controls(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from kicad_mcp import module_code

    roles = ["relay", "motor_in1", "motor_in2", "servo", "sda", "scl"]
    pins = {i: "PIN_" + role.upper() for i, role in enumerate(roles)}
    devices = [dict(kind=role, gpio=i, module="RELAY_LOW") for i, role in enumerate(roles)]
    devices[4]["modules"] = [dict(model="SHT31", address=0x44), dict(model="BH1750", address=0x23)]
    defs, setup, loop = [], [], []
    module_code.emit(devices, pins, True, defs, setup, loop)
    machine = SimpleNamespace(PWM=MagicMock())
    monkeypatch.setitem(__import__("sys").modules, "machine", machine)
    pin = MagicMock(side_effect=lambda n, *a, **kw: MagicMock())
    env = {name: n for n, name in pins.items()}
    env.update(Pin=pin, sleep_ms=MagicMock(), bus=MagicMock())
    exec("\n".join(defs + setup), env)
    assert [c.kwargs["value"] for c in pin.call_args_list] == [1, 0, 0]
    machine.PWM.assert_not_called()
    env["set_relay"](True)
    env["relay"].value.assert_called_once_with(False)
    env["set_motor"](-1)
    env["motor_b"].on.assert_called_once()
    env["motor_a"].on.assert_not_called()
    env["set_servo"](90)
    assert machine.PWM.call_args.kwargs["duty_ns"] == 1500000
    assert env["sht_word"](bytes.fromhex("beef92")) == 0xbeef
    with pytest.raises(ValueError):
        env["sht_word"](bytes.fromhex("beef00"))


def test_incomplete_ports():
    result = peripherals.infer(CODE.replace("#define PIN_MISO 13", "").replace("pinMode(PIN_MOTOR_IN2, OUTPUT);", ""))
    assert {"SCK", "CS", "MOSI", "MOTOR_IN1", "MOTOR_IN2"} <= set(result["unresolved"])
    assert not any(v in {"SPI", "H_BRIDGE"} for _, v, _ in result["parts"])


@pytest.mark.requires_kicad
def test_esp32_s3_example(tmp_path):
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / "examples" / "firmware_modules"
    sheet = tmp_path / "modules.kicad_sch"
    sheet.write_bytes((example / sheet.name).read_bytes())
    assert s.kcli.erc_violation_count(s.install(), sheet) == 0
    data = s._read_schematic_netlist(str(sheet), None)
    pins = {n["name"]: {p["reference"] + "." + p["pin"] for p in n["nodes"]}
            for n in data["nets"]}
    assert {"C1.1", "C2.1", "J11.2", "U1.3", "R8.1", "R9.1"} <= pins["+3V3"]
    assert {"C1.2", "C2.2", "C3.2", "J11.1", "J12.1", "R10.2", "SW1.2", "SW2.2"} <= pins["GND"]
    assert pins["/EN"] == {"U1.45", "R8.2", "C3.1", "SW1.1"}
    assert pins["/BOOT"] == {"U1.4", "R9.2", "SW2.1"}
    assert pins["/STRAP46"] == {"U1.44", "R10.1"}
    assert pins["/U0_TX"] == {"U1.39", "J12.2"}
    assert pins["/U0_RX"] == {"U1.40", "J12.3"}
    for target, path in [("esp32", "diagnostics/diagnostics.ino"), ("micropython", "main.py")]:
        result = peripherals.generate(data, "U1", target)
        assert result["content"] == (example / path).read_text(encoding="utf-8")
