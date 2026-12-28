"""Pin mapping for Microchip AVR and PIC: C macros to symbol pins and back."""
import pytest

from kicad_mcp import cortex, firmware, peripherals
from kicad_mcp import server as s


@pytest.mark.parametrize("value,pin", [
    # AVR
    ("PB5", "PB5"), ("PINB5", "PB5"), ("PORTB5", "PB5"), ("DDB5", "PB5"), ("(1 << PB5)", "PB5"), ("_BV(PB5)", "PB5"),
    # PIC: XC8 and XC16
    ("RB0", "RB0"), ("LATBbits.LATB0", "RB0"), ("PORTBbits.RB0", "RB0"), ("TRISBbits.TRISB0", "RB0"),
    ("_LATB0", "RB0"), ("_RB15", "RB15"), ("GPIObits.GP2", "GP2"), ("TRISIObits.TRISIO2", "GP2")])
def test_ways_of_writing_one_pin(value, pin):
    assert firmware.extract(f"#define LED_PIN {value}")["assignments"] == {pin: "LED"}


def test_an_avr_port_beside_a_bit_number():
    for code in ("#define LED_PORT PORTB\n#define LED_PIN 5",
                 "#define LED_DDR DDRB\n#define LED_PIN 5",
                 "#define LED_PORT PORTB\n#define LED_PIN PIN5_bm",
                 "#define LED_PORT PORTB\n#define LED_DDR DDRB\n#define LED_INPUT PINB\n#define LED_PIN PIN5_bp"):
        assert firmware.extract(code)["assignments"] == {"PB5": "LED"}, code
    # a mask without its port is not a GPIO number
    assert firmware.extract("#define LED_PIN PIN5_bm\n#define PIN_X 2")["assignments"] == {"GPIO2": "X"}


def test_pic_register_macros_name_the_signal():
    code = """#define LED_TRIS TRISBbits.TRISB0
#define LED_LAT LATBbits.LATB0
#define LED_PORT PORTBbits.RB0
#define BUTTON_WPU WPUBbits.WPUB1
#define HEARTBEAT LATCbits.LATC2
"""
    assert firmware.extract(code)["assignments"] == {"RB0": "LED", "RB1": "BUTTON", "RC2": "HEARTBEAT"}
    wrong = firmware.extract("#define LED_LAT LATBbits.LATC0\n#define PIN_X 2")
    assert wrong["assignments"] == {"GPIO2": "X"}


class Pin:
    def __init__(self, name):
        self.name = name


def test_pic_pins_meet_the_symbol():
    pins = [Pin("AN0/RA0"), Pin("INT/RB0"), Pin("SPP0/RD0")]
    assert cortex.resolve({"RA0": "A", "RB0": "B"}, pins) == {"AN0/RA0": "A", "INT/RB0": "B"}
    # RP15 is a remappable-pin number, not port P
    assert cortex.pin("RP15/RB15") == ("RB15", 1, 15)


@pytest.mark.parametrize("target,function,pin", [
    ("avr", "XTAL1/PB6", "PB6"), ("avr", "PL7", "PL7"), ("pic", "INT/RB0", "RB0"), ("pic", "GP2", "GP2")])
def test_round_trip(target, function, pin):
    result = firmware.generate([{"pin": "9", "name": function, "net": "/STATUS_LED"}], target, {})
    assert result["filename"] == "pins.h" and not result["skipped"]
    assert firmware.extract(result["content"])["assignments"] == {pin: "STATUS_LED"}


def test_a_pin_of_another_kind_is_skipped():
    for target, function in (("avr", "INT/RB0"), ("pic", "PB0"), ("cortex_m", "INT/RB0")):
        result = firmware.generate([{"pin": "9", "name": function, "net": "/LED"}], target, {})
        assert [p["name"] for p in result["skipped"]] == [function], target
    digits = firmware.generate([{"pin": "9", "name": "PB0", "net": "/3V3_EN"}], "avr", {})
    assert digits["skipped"] and "#define" not in digits["content"]


# The C of each toolchain's examples, for the same two parts: a LED output and a pulled-up button.
SOURCES = {
    "avr": """#define LED_PIN PB5
#define BUTTON_PIN PD2
DDRB |= (1 << LED_PIN);
DDRD &= ~(1 << BUTTON_PIN);
PORTD |= (1 << BUTTON_PIN);""",
    "avr-port": """#define LED_DDR DDRB
#define LED_PORT PORTB
#define LED_PIN 5
#define BUTTON_DDR DDRD
#define BUTTON_PORT PORTD
#define BUTTON_PIN 2
LED_DDR |= _BV(LED_PIN);
BUTTON_DDR &= ~_BV(BUTTON_PIN);
BUTTON_PORT |= _BV(BUTTON_PIN);""",
    "mcc": """#define LED_LAT LATBbits.LATB0
#define LED_SetPullup() do { WPUBbits.WPUB0 = 1; } while(0)
#define BUTTON_SetHigh() do { LATBbits.LATB1 = 1; } while(0)
#define BUTTON_PORT PORTBbits.RB1
LED_SetDigitalOutput();
BUTTON_SetPullup();
if (!BUTTON_GetValue()) LED_Toggle();""",
    "xc8": """#define LED_TRIS TRISBbits.TRISB0
#define BUTTON_TRIS TRISBbits.TRISB1
#define BUTTON_WPU WPUBbits.WPUB1
LED_TRIS = 0;
BUTTON_TRIS = 1;
BUTTON_WPU = 1;""",
}


@pytest.mark.parametrize("sdk", SOURCES)
def test_led_and_button_are_inferred(sdk):
    plan = peripherals.infer(SOURCES[sdk])
    assert not plan["unresolved"], plan
    assert [p[1] for p in plan["parts"]] == ["1k", "LED", "SW_Push"], plan


@pytest.mark.requires_kicad
@pytest.mark.parametrize("sdk,lib,target", [
    ("avr", "MCU_Microchip_ATmega:ATmega328P-P", "avr"),
    ("mcc", "MCU_Microchip_PIC18:PIC18F4550-IP", "pic")])
def test_microchip_c_becomes_a_schematic_and_comes_back(tmp_path, sdk, lib, target):
    path = str(tmp_path / "demo.kicad_sch")
    result = s.create_firmware_schematic(path, lib, SOURCES[sdk])
    assert len(result["external"]) == 3 and not result["unresolved"], result
    back = s.generate_firmware_pinout(path, "U1", target)
    found = firmware.extract(back["content"])["assignments"]
    assert {pin for pin, net in found.items() if net in ("LED", "BUTTON")} == (
        {"PB5", "PD2"} if target == "avr" else {"RB0", "RB1"}), back


@pytest.mark.requires_kicad
@pytest.mark.parametrize("lib,pin", [("MCU_Microchip_PIC18:PIC18F4550-IP", "RB0"),
                                     ("MCU_Microchip_ATmega:ATmega328P-P", "PB6")])
def test_an_extracted_pin_reaches_a_pin_with_other_functions(tmp_path, lib, pin):
    sheet = s.create_pinout_schematic(str(tmp_path / "demo.kicad_sch"), lib, {pin: "LED"})
    assert not sheet["unmatched_assignments"], sheet
