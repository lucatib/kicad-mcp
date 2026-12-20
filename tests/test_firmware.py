import pytest

from kicad_mcp import server as s


@pytest.mark.parametrize("target,function", [
    ("esp32", "IO4"), ("arduino", "GPIO4"), ("micropython", "GPIO4"),
    ("zephyr", "PA5"), ("stm32", "PA5")])
def test_round_trip(target, function):
    pins = [{"pin": "12", "name": function, "net": "/STATUS_LED"}]
    blink = "/STATUS_LED" if function.endswith("4") else None
    result = s.firmware.generate(pins, target, {}, blink)
    if target == "micropython":
        compile(result["content"], "main.py", "exec")
    expected = "GPIO4" if blink else "PA5"
    assert s.extract_firmware_pinout(result["content"])["assignments"] == {expected: "STATUS_LED"}


def test_literals():
    result = s.extract_firmware_pinout("""/* #define PIN_BAD 1 */
constexpr int LED_PIN = GPIO_NUM_4;
PIN_BUTTON = 5 # input
#define PIN_UNKNOWN (1 + 2)
PIN_OTHER = 8 // 2
""")
    assert result["assignments"] == {"GPIO4": "LED", "GPIO5": "BUTTON"}
    assert result["skipped_lines"] == [4, 5]
    assert "error" in s.extract_firmware_pinout("PIN_A = 2\nPIN_B = 2")
    assert "error" in s.extract_firmware_pinout("#define PIN_LED_PORT GPIOA")


@pytest.mark.requires_kicad
def test_schematic(tmp_path):
    path = str(tmp_path / "demo.kicad_sch")
    mapping = s.extract_firmware_pinout("#define PIN_LED 4")["assignments"]
    sheet = s.create_pinout_schematic(path, "RF_Module:ESP32-S3-MINI-1", mapping)
    assert sheet.get("connected"), sheet
    result = s.generate_firmware_pinout(path, "U1", "esp32", blink_net="/LED")
    assert "pinMode(PIN_LED, OUTPUT)" in result.get("content", ""), result
    assert s.extract_firmware_pinout(result["content"])["assignments"] == mapping

def test_inline_pinout_with_root(tmp_path, monkeypatch):
    from kicad_mcp import access
    monkeypatch.setattr(access.POLICY, "roots", [tmp_path])
    assert s.extract_firmware_pinout("#define PIN_LED 4")["assignments"]
