from pathlib import Path

import pytest

from kicad_mcp import peripherals, server as s, stm32
from kicad_mcp.errors import ToolInputError

CUBE = """
#define LD2_Pin GPIO_PIN_5
#define LD2_GPIO_Port GPIOA
#define B1_GPIO_Port GPIOC
#define B1_Pin GPIO_PIN_13
HAL_GPIO_TogglePin(LD2_GPIO_Port, LD2_Pin);
HAL_GPIO_ReadPin(B1_GPIO_Port, B1_Pin);
"""


def test_cube_pairs():
    assert s.extract_firmware_pinout(CUBE)["assignments"] == {"PA5": "LD2", "PC13": "B1"}
    assert "error" in s.extract_firmware_pinout(CUBE.replace("GPIO_PIN_5", "other"))
    assert "error" in s.extract_firmware_pinout(CUBE+"#define PIN_OTHER PA5")
    assert "error" in s.extract_firmware_pinout(CUBE+"#define LD2_Pin GPIO_PIN_7")
    plan = peripherals.infer(CUBE.replace("LD2_GPIO_Port, LD2_Pin", "B1_GPIO_Port, LD2_Pin"))
    assert plan["unresolved"] == ["LD2"]


def test_polarity_and_family():
    data = {"components": [{"reference": "U1", "part": "STM32F401RETx"}]}
    led = dict(kind="led", gpio="PB0", net="/LED", active_high=False)
    result = stm32.diagnostics(data, "U1", [led, dict(kind="pot", net="/POT", gpio="PA0")], [])
    assert "PIN_LED_MASK, GPIO_PIN_SET" in result["content"]
    assert result["skipped"] == ["/POT"]
    data["components"][0]["part"] = "OTHER"
    with pytest.raises(ToolInputError):
        stm32.diagnostics(data, "U1", [led], [])


@pytest.mark.requires_kicad
def test_cube_round_trip(tmp_path):
    path = str(tmp_path / "gpio.kicad_sch")
    result = s.create_firmware_schematic(path, "MCU_ST_STM32F4:STM32F401RETx", CUBE)
    assert len(result.get("external", [])) == 3, result
    assert not result["unresolved"]
    output = s.generate_peripheral_firmware(path, target="stm32")
    assert output.get("mcu") == "STM32F401RETx", output
    example = Path(__file__).resolve().parents[1] / "examples/stm32_gpio/src/main.c"
    assert output["content"] == example.read_text(encoding="utf-8")
    repeat = peripherals.infer(output["content"])
    assert repeat["assignments"] == result["assignments"]
    assert not repeat["unresolved"] and len(repeat["parts"]) == 3
