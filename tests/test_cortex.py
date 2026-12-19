import os
from pathlib import Path
import shutil
import subprocess

import pytest

from kicad_mcp import cortex, firmware, peripherals, server as s
from kicad_mcp.errors import ToolInputError


CORES = "m0 m0plus m1 m3 m4 m7 m23 m33 m35p m52 m55 m85".split()
EXAMPLE = Path(__file__).resolve().parents[1] / "examples/cortex_m"


def compile_arm(path, cpu):
    compiler = os.environ.get("ARM_GCC") or shutil.which("arm-none-eabi-gcc")
    if not compiler:
        pytest.skip("Set ARM_GCC or install arm-none-eabi-gcc")
    subprocess.run([compiler, "-std=c11", "-ffreestanding", "-Wall", "-Wextra", "-Werror",
                    "-mthumb", "-mcpu=cortex-"+cpu, "-mfloat-abi=soft", "-Os", "-c", str(path),
                    "-o", str(path.with_suffix(".o"))], check=True)


def bindings():
    roles = "LED BUTTON POT DHT22 SDA SCL TX RX SCK MISO MOSI CS RELAY_LOW MOTOR_IN1 MOTOR_IN2 SERVO"
    # a Nucleo-F401RE: its own LED, button and ST-Link serial port, the rest on free header pins
    pins = "PA5 PC13 PA0 PB5 PB9 PB8 PA2 PA3 PB13 PB14 PB15 PB12 PC7 PA8 PA10 PB6"
    text = [cortex.define(k, p, k) for k, p in zip(roles.split(), pins.split())]
    text += ["#define CM_UART_BAUD 9600", "#define CM_SHT31_ADDR 0x44",
             "#define CM_BH1750_ADDR 0x23", "#define CM_SSD1306_ADDR 0x3C"]
    return "\n".join(text)


def test_literal():
    assert firmware.extract("#define PIN_LED NRF_GPIO_PIN_MAP(0, 7)")["assignments"] == {"P0.07": "LED"}
    assert firmware.extract("#define PIN_LED PIN_PA17")["assignments"] == {"PA17": "LED"}
    assert cortex.pin("AIN5/P0.29") == ("P0.29", 0, 29)
    assert cortex.pin("P1[18]") == ("P1[18]", 1, 18)
    assert cortex.pin("PA1/PB2") is None
    assert cortex.pin("42") is None
    with pytest.raises(ToolInputError):
        firmware.extract('#define PIN_LED CM_PIN("PA2", 0, 1, LED)')
    with pytest.raises(ToolInputError):
        peripherals.infer(bindings().replace("0x44", "0x70"))


@pytest.mark.requires_kicad
@pytest.mark.parametrize("lib,led,button,cpu", [
    ("MCU_ST_STM32F4:STM32F401RETx", "PA5", "PC13", "m4"),
    ("MCU_Nordic:nRF52840", "P0.13", "P0.11", "m4"),
    ("MCU_NXP_LPC:LPC1768FBD100", "P1[18]", "P0[23]", "m3"),
    ("MCU_Microchip_SAMD:ATSAMD21G18A-A", "PA17", "PA02", "m0plus"),
    ("MCU_RaspberryPi:RP2040", "GPIO25", "GPIO26", "m0plus"),
    ("MCU_RaspberryPi:RP2350A", "GPIO25", "GPIO26", "m33"),
    ("MCU_NXP_Kinetis:MKL25Z128VFM4", "PTA1", "PTB0", "m0plus"),
    ("MCU_SiliconLabs:EFM32G230F128G-E-QFN64", "PA5", "PB7", "m3"),
])
def test_round_trip(tmp_path, lib, led, button, cpu):
    text = cortex.define("LED", led, "LED")+"\n"+cortex.define("BUTTON", button, "BUTTON")
    path = str(tmp_path / "demo.kicad_sch")
    result = s.create_firmware_schematic(path, lib, text)
    assert len(result.get("external", [])) == 3, result
    output = s.generate_peripheral_firmware(path, target="cortex_m")
    assert "content" in output, output
    assert firmware.extract(output["content"])["assignments"] == {led: "LED", button: "BUTTON"}
    pinout = s.generate_firmware_pinout(path, "U1", "cortex_m")
    assert firmware.extract(pinout["content"])["assignments"] == {led: "LED", button: "BUTTON"}
    if os.environ.get("ARM_GCC") or shutil.which("arm-none-eabi-gcc"):
        source = tmp_path / "diagnostics.c"
        source.write_text(output["content"])
        compile_arm(source, cpu)


@pytest.mark.requires_kicad
def test_peripheral_schematic(tmp_path):
    path = str(tmp_path / "demo.kicad_sch")
    result = s.create_firmware_schematic(path, "MCU_ST_STM32F4:STM32F401RETx", bindings())
    assert result.get("unresolved") == [], result
    output = s.generate_peripheral_firmware(path, target="cortex_m")
    assert len(output.get("devices", [])) == 16, output
    assert output["content"] == (EXAMPLE / "src/diagnostics.c").read_text()
    assert output["board"]["files"]["board.c"] == (EXAMPLE / "src/board.c").read_text()
    assert output["board"]["files"]["board.ld"] == (EXAMPLE / "board.ld").read_text()
    assert peripherals.infer(output["content"])["assignments"] == result["assignments"]


@pytest.mark.parametrize("cpu", CORES)
def test_compile_all_peripherals(tmp_path, cpu):
    path = tmp_path / "diagnostics.c"
    shutil.copyfile(EXAMPLE / "src/diagnostics.c", path)
    compile_arm(path, cpu)


# The C each vendor's SDK examples use, for the same two parts: a LED output and a pulled-up button.
VENDOR_C = {
    "pico-sdk": ("MCU_RaspberryPi:RP2040", "GPIO25", "GPIO14", """
#define LED_PIN 25u
#define BUTTON_PIN (14)
gpio_set_dir(LED_PIN, GPIO_OUT);
gpio_set_dir(BUTTON_PIN, GPIO_IN);
gpio_pull_up(BUTTON_PIN);"""),
    "nrfx": ("MCU_Nordic:nRF52840", "P0.13", "P1.02", """
#define LED_PIN NRF_GPIO_PIN_MAP(0, 13)
#define BUTTON_PIN NRF_GPIO_PIN_MAP(1, 2)
nrf_gpio_cfg_output(LED_PIN);
nrf_gpio_cfg_input(BUTTON_PIN, NRF_GPIO_PIN_PULLUP);"""),
    "asf4": ("MCU_Microchip_SAMD:ATSAMD21G18A-A", "PA17", "PA02", """
#define LED_PIN PORT_PA17
#define BUTTON_PIN GPIO(GPIO_PORTA, 2)
gpio_set_pin_direction(LED_PIN, GPIO_DIRECTION_OUT);
gpio_set_pin_direction(BUTTON_PIN, GPIO_DIRECTION_IN);
gpio_set_pin_pull_mode(BUTTON_PIN, GPIO_PULL_UP);"""),
    "emlib": ("MCU_SiliconLabs:EFM32G230F128G-E-QFN64", "PA5", "PB7", """
#define LED_PORT gpioPortA
#define LED_PIN 5
#define BUTTON_PORT gpioPortB
#define BUTTON_PIN 7
GPIO_PinModeSet(LED_PORT, LED_PIN, gpioModePushPull, 0);
GPIO_PinModeSet(BUTTON_PORT, BUTTON_PIN, gpioModeInputPull, 1);"""),
    "mcuxpresso": ("MCU_NXP_Kinetis:MKL25Z128VFM4", "PTA1", "PTB0", """
#define BOARD_LED_GPIO GPIOA
#define BOARD_LED_GPIO_PIN 1U
#define BOARD_SW1_GPIO GPIOB
#define BOARD_SW1_GPIO_PIN 0U
GPIO_PortToggle(BOARD_LED_GPIO, 1u << BOARD_LED_GPIO_PIN);
if (!GPIO_PinRead(BOARD_SW1_GPIO, BOARD_SW1_GPIO_PIN)) { }"""),
    "lpcopen": ("MCU_NXP_LPC:LPC1768FBD100", "P1[18]", "P0[23]", """
#define LED0_PORT 1
#define LED0_PIN 18
#define BUTTON_PORT 0
#define BUTTON_PIN 23
Chip_GPIO_SetPinDIROutput(LPC_GPIO, LED0_PORT, LED0_PIN);
Chip_IOCON_PinMux(LPC_IOCON, BUTTON_PORT, BUTTON_PIN, IOCON_MODE_PULLUP, IOCON_FUNC0);"""),
}


@pytest.mark.requires_kicad
@pytest.mark.parametrize("sdk", VENDOR_C)
def test_vendor_c_becomes_a_schematic_and_comes_back(tmp_path, sdk):
    lib, led, button, code = VENDOR_C[sdk]
    path = str(tmp_path / "demo.kicad_sch")
    result = s.create_firmware_schematic(path, lib, code)
    assert {c["pin_name"].split("/")[0] for c in result.get("connected", [])} == {led, button}, result
    assert len(result["external"]) == 3 and not result["unresolved"], result
    back = s.generate_peripheral_firmware(path, target="cortex_m")
    assert {d["kind"]: d["gpio"] for d in back["devices"]} == {"led": led, "button": button}


def test_a_pin_number_with_a_port_beside_it_is_never_a_gpio_number():
    ports = "#define LED_PORT gpioPortA\n#define LED_PIN 5\n"
    assert firmware.extract(ports)["assignments"] == {"PA5": "LED"}
    unknown = firmware.extract("#define LED_PORT my_port()\n#define LED_PIN 5\n#define PIN_OTHER 7\n")
    assert unknown["assignments"] == {"GPIO7": "OTHER"} and unknown["skipped_lines"] == [1, 2]


def test_a_pulled_down_button_is_not_drawn_to_ground():
    code = VENDOR_C["emlib"][3].replace("gpioModeInputPull, 1", "gpioModeInputPull, 0")
    assert peripherals.infer(code)["unresolved"] == ["BUTTON"]


class Pin:
    def __init__(self, name):
        self.name = name


def test_notations_meet_the_symbol_by_port_and_bit():
    lpc = [Pin("P1[18]"), Pin("P0[23]")]
    assert cortex.resolve({"P1_18": "A", "P0.23": "B"}, lpc) == {"P1[18]": "A", "P0[23]": "B"}
    assert cortex.resolve({"P0.2": "A"}, [Pin("P0.02/AIN0")]) == {"P0.02/AIN0": "A"}
    assert cortex.resolve({"PA1": "A"}, [Pin("PTA1")]) == {"PTA1": "A"}
    # a bare number is the same pin only where the vendor numbers them so
    nordic = [Pin("P0.13"), Pin("P1.02")]
    assert cortex.resolve({"GPIO34": "A"}, nordic, "MCU_Nordic:nRF52840") == {"P1.02": "A"}
    assert cortex.resolve({"GPIO13": "A"}, [Pin("P0[13]")], "MCU_NXP_LPC:LPC1768FBD100") == {"GPIO13": "A"}
    assert cortex.resolve({"GPIO5": "A"}, [Pin("PA5")], "MCU_ST_STM32F4:STM32F401RETx") == {"GPIO5": "A"}


def test_the_display_is_switched_on_before_pixels():
    code = cortex.OLED
    init = code[code.index("int cm_ssd1306_init"):code.index("int cm_ssd1306_page")]
    assert "0x8D,0x14" in init and "0xAF" in init  # charge pump, display on
