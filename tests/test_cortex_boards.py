"""Board adapters: complete images per MCU family, their boot data, and the bus code run in QEMU."""
import os
from pathlib import Path
import shutil
import struct
import subprocess

import pytest

from kicad_mcp import cortex, cortex_boards as boards, server as s

HERE = Path(__file__).parent
ROLES = "LED BUTTON POT DHT22 SDA SCL TX RX SCK MISO MOSI CS RELAY_LOW MOTOR_IN1 MOTOR_IN2 SERVO".split()
PARTS = """MCU_ST_STM32F0:STM32F030R8Tx MCU_ST_STM32F1:STM32F103C8Tx MCU_ST_STM32F3:STM32F303VCTx
MCU_ST_STM32F4:STM32F401RETx MCU_ST_STM32F7:STM32F746ZGTx MCU_ST_STM32G0:STM32G071RBIx
MCU_ST_STM32G4:STM32G431RBTx MCU_ST_STM32L4:STM32L475VGTx MCU_Nordic:nRF52832-QFxx MCU_Nordic:nRF52840
MCU_NXP_LPC:LPC1768FBD100 MCU_NXP_Kinetis:MKL25Z128VFM4 MCU_Microchip_SAMD:ATSAMD21G18A-A
MCU_RaspberryPi:RP2040 MCU_RaspberryPi:RP2350A MCU_SiliconLabs:EFM32G230F128G-E-QFN64""".split()


def gcc():
    compiler = os.environ.get("ARM_GCC") or shutil.which("arm-none-eabi-gcc")
    if not compiler:
        pytest.skip("Set ARM_GCC or install arm-none-eabi-gcc")
    return compiler


def tool(*command, **kw):
    done = subprocess.run([str(c) for c in command], stdin=subprocess.DEVNULL, capture_output=True, text=True, **kw)
    assert done.returncode == 0 and not done.stderr, done.stdout + done.stderr
    return done.stdout


def build(folder, files, flags, *extra):
    for name, text in files.items():
        (folder / name).write_text(text, newline="\n")
    elf = folder / "firmware.elf"
    sources = [folder / n for n in files if n.endswith(".c")]
    tool(gcc(), *flags, "-Wextra", "-Werror", "-T", folder / "board.ld", *sources, *extra, "-o", elf)
    image = folder / "firmware.bin"
    tool(Path(gcc()).with_name(Path(gcc()).name.replace("gcc", "objcopy")), "-O", "binary", elf, image)
    return elf, image.read_bytes()


def qemu(machine, elf):
    run = os.environ.get("QEMU_ARM") or shutil.which("qemu-system-arm")
    if not run:
        pytest.skip("Set QEMU_ARM or install qemu-system-arm")
    done = subprocess.run([run, "-M", machine, "-display", "none", "-serial", "none", "-monitor", "none",
                           "-semihosting-config", "enable=on,target=native", "-kernel", str(elf)],
                          stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    return done.stdout + done.stderr


def test_unknown_parts_get_no_adapter():
    for part in ("STM32H743ZITx", "STM32L552ZETx", "nRF5340-QKxx", "LPC1788FBD208", "EFM32GG990F1024", "ATSAMD51J19A-A",
                 "ESP32-S3"):
        assert boards.adapter(part) is None, part


def words(image, offset, count):
    return struct.unpack_from(f"<{count}I", image, offset)


def check_boot(lib, image):
    """What each boot ROM insists on before it starts the program."""
    first = 0x100 if lib.endswith("RP2040") else 0
    stack, reset = words(image, first, 2)
    assert (0x10000000 <= stack <= 0x20090000) and stack % 8 == 0 and reset & 1
    if "LPC17" in lib:
        assert sum(words(image, 0, 8)) % 2**32 == 0
        assert words(image, 0x2FC, 1) == (0xFFFFFFFF,)
    if "MKL25" in lib:  # any other value here can lock the chip for good
        assert words(image, 0x400, 4) == (0xFFFFFFFF,) * 3 + (0xFFFFFFFE,)
    if "RP2040" in lib:
        crc = 0xFFFFFFFF
        for byte in image[:252]:
            crc ^= byte << 24
            for _ in range(8):
                crc = (crc << 1 ^ (0x04C11DB7 if crc >> 31 else 0)) & 0xFFFFFFFF
        assert words(image, 252, 1) == (crc,)
    if "RP2350" in lib:
        at = image.index(struct.pack("<I", 0xFFFFDED3))
        assert at % 4 == 0 and at < 4096 - 28
        assert words(image, at, 7) == (0xFFFFDED3, 0x10210142, 0x203, 0x10000000, 0x3FF, 0, 0xAB123579)


@pytest.mark.requires_kicad
@pytest.mark.parametrize("lib", PARTS, ids=lambda p: p.split(":")[1])
def test_schematic_to_complete_image(tmp_path, lib):
    pins = [p for p in (cortex.pin(p.name) for p in s.symbol_index(tmp_path).pins(lib)) if p][:16]
    assert len(pins) == 16
    text = "\n".join([cortex.define(r, p[0], r) for r, p in zip(ROLES, pins)] + [
        "#define CM_UART_BAUD 9600", "#define CM_SHT31_ADDR 0x44", "#define CM_BH1750_ADDR 0x23",
        "#define CM_SSD1306_ADDR 0x3C"])
    path = str(tmp_path / "demo.kicad_sch")
    made = s.create_firmware_schematic(path, lib, text)
    assert made.get("unresolved") == [], made
    result = s.generate_peripheral_firmware(path, target="cortex_m")
    board = result["board"]
    folder = tmp_path / "fw"
    folder.mkdir()
    # keep the functions nothing calls yet, or the linker would not miss what they need
    flags = [f for f in board["flags"] if f != "-Wl,--gc-sections"]
    elf, image = build(folder, {"diagnostics.c": result["content"], **board["files"]}, flags)
    assert len(image) < 16384
    check_boot(lib, image)


def test_second_stage_boot_is_the_source_beside_it(tmp_path):
    """The RP2040 boot block is embedded assembled; it must match its own source."""
    (tmp_path / "boot2.S").write_text(boards.BOOT2_SOURCE, newline="\n")
    out = tmp_path / "boot2.o"
    tool(gcc(), "-mcpu=cortex-m0plus", "-mthumb", "-c", tmp_path / "boot2.S", "-o", out)
    tool(Path(gcc()).with_name(Path(gcc()).name.replace("gcc", "objcopy")), "-O", "binary", "-j", ".text", out,
         tmp_path / "boot2.bin")
    code = (tmp_path / "boot2.bin").read_bytes()
    assert len(code) <= 252
    assert struct.pack("<63I", *boards.BOOT2[:63]) == code.ljust(252, b"\0")


# one part for each cm_adc, and for each set of channels inside a family
ADC_PARTS = """STM32F030R8Tx STM32F103C8Tx STM32F301C8Tx STM32F303VCTx STM32F302CCTx STM32F303VETx STM32F373CCTx STM32F401RETx STM32F746ZGTx
STM32G031K8Tx STM32G071RBIx STM32G431RBTx STM32L475VGTx nRF52832-QFxx LPC1768FBD100 MKL25Z128VFM4 ATSAMD21G18A-A RP2040 RP2350A
RP2350B EFM32G230F128G-E-QFN64""".split()


@pytest.mark.parametrize("part", ADC_PARTS)
def test_adc_compiles_for_the_chip(tmp_path, part):
    board = boards.adapter(part)
    main = ("int cm_adc(unsigned);\nvolatile int reading;\nvoid diagnostics_init(void) {}\n"
            "void diagnostics_tick(void) { reading = cm_adc(reading); }\n")
    build(tmp_path, dict(board["files"], **{"diagnostics.c": main}), board["flags"])


def test_buses_against_simulated_devices(tmp_path):
    (tmp_path / "bus.c").write_text(boards.BUS, newline="\n")
    (tmp_path / "dht.c").write_text(cortex.DHT, newline="\n")
    l4 = boards.adapter("STM32L475VGTx")
    (tmp_path / "board.ld").write_text(l4["files"]["board.ld"], newline="\n")
    elf = tmp_path / "sim.elf"
    tool(gcc(), *l4["flags"], "-Wextra", "-Werror", "-Wno-unused-function", "-I", tmp_path, "-T", tmp_path / "board.ld",
         HERE / "cortex_bus_sim.c", "-o", elf)
    out = qemu("b-l475e-iot01a", elf)
    assert out.count("ok ") == 21 and "FAIL" not in out, out


GPIO_MAIN = r"""
#include <stdint.h>
void cm_output(unsigned, int); void cm_write(unsigned, int); void cm_input_pullup(unsigned); int cm_read(unsigned);
void cm_sleep(unsigned);
static int host(int op, const void *arg) {
    register int r0 __asm__("r0") = op; register const void *r1 __asm__("r1") = arg;
    __asm__ volatile("bkpt 0xAB" : "+r"(r0) : "r"(r1) : "memory"); return r0;
}
static uint32_t filled = 0x1234; static uint32_t zero;
static void check(int good, const char *what) { host(4, good ? "ok " : "FAIL "); host(4, what); host(4, "\n"); }
int main(void) {
    static const unsigned pins[] = {PINS};
    check(filled == 0x1234 && !zero, "startup fills RAM");
    for (unsigned i = 0; i < sizeof pins/sizeof *pins; ++i) {
        unsigned p = pins[i];
        cm_input_pullup(p); check(cm_read(p) == 1, "pull-up");
        cm_output(p, 0); check(cm_read(p) == 0, "output low");
        cm_write(p, 1); check(cm_read(p) == 1, "output high");
        cm_write(p, 0); check(cm_read(p) == 0, "output low again");
    }
    cm_sleep(20); check(1, "sleep returns");
    host(0x18, (void *)0x20026);
    for (;;) { }
}
"""


@pytest.mark.parametrize("part,machine,pins", [
    ("STM32L475VGTx", "b-l475e-iot01a", "5, 32+14, 64+13"),
    ("nRF52832-QFxx", "microbit", "4, 13, 21"),  # the nRF51 there has the same GPIO registers
])
def test_gpio_on_an_emulated_chip(tmp_path, part, machine, pins):
    board = boards.adapter(part)
    files = dict(board["files"], **{"main.c": GPIO_MAIN.replace("PINS", pins)})
    files["diagnostics.c"] = "void diagnostics_init(void) {}\nvoid diagnostics_tick(void) {}\n"
    flags = board["flags"]
    if machine == "microbit":
        flags = [f.replace("cortex-m4", "cortex-m0") for f in flags]
        files["board.ld"] = files["board.ld"].replace("LENGTH = 24K", "LENGTH = 16K")
    elf, _ = build(tmp_path, files, flags)
    out = qemu(machine, elf)
    assert out.count("ok ") == 14 and "FAIL" not in out, out


def test_adc_setup_on_an_emulated_chip(tmp_path):
    """QEMU has the ADC registers but never ends a conversion, so this stops at the setup and the timeout."""
    board = boards.adapter("STM32F405RGTx")
    main = GPIO_MAIN[:GPIO_MAIN.index("int main")] + """int cm_adc(unsigned);
int main(void) {
    cm_adc(64+5);
    check(*(volatile uint32_t *)0x40012034 == 15, "PC5 is channel 15");
    cm_adc(32+1);
    check(*(volatile uint32_t *)0x40012034 == 9, "PB1 is channel 9");
    check(cm_adc(8) < 0 && cm_adc(32+2) < 0 && cm_adc(96) < 0, "pins without a channel");
    check(filled == 0x1234 && !zero, "startup fills RAM");
    cm_sleep(1);
    host(0x18, (void *)0x20026);
    for (;;) { }
}
"""
    files = dict(board["files"], **{"main.c": main})
    files["diagnostics.c"] = "void diagnostics_init(void) {}\nvoid diagnostics_tick(void) {}\n"
    elf, _ = build(tmp_path, files, board["flags"])
    out = qemu("netduinoplus2", elf)
    assert out.count("ok ") == 4 and "FAIL" not in out, out


def test_the_result_says_what_the_board_cannot_do():
    def made(part, *nets):
        data = {"components": [{"reference": "U1", "library": "MCU", "part": part},
                               {"reference": "RV1", "library": "Device", "part": "R_Potentiometer"}],
                "nets": nets}
        return cortex.generate(data, "U1")

    def net(name, *nodes):
        return {"name": name, "nodes": [{"reference": r, "pin": p, "function": f} for r, p, f in nodes]}

    def pot(function):
        return (net("/POT", ("U1", "2", function), ("RV1", "2", "2")), net("+3V3", ("RV1", "1", "1")),
                net("GND", ("RV1", "3", "3")))

    assert "does not read P0.06" in made("nRF52840", *pot("P0.06"))["review"]
    assert "does not read" not in made("nRF52840", *pot("P0.02"))["review"]
    assert "does not read" not in made("STM32F401RETx", *pot("PA0"))["review"]
    uart = [net("/TX", ("U1", "2", "P0[2]"), ("J1", "2", "Pin_2")), net("/RX", ("U1", "3", "P0[3]"), ("J1", "3", "Pin_3")),
            net("GND", ("J1", "1", "Pin_1"))]
    for baud, refused in (("9600", False), ("115200", True)):  # 4 MHz is too slow for 115200 in software
        data = {"components": [{"reference": "U1", "library": "MCU", "part": "LPC1768FBD100"},
                               {"reference": "J1", "library": "Connector_Generic", "part": "Conn_01x03",
                                "value": f"UART_{baud}"}], "nets": uart}
        assert ("too fast" in cortex.generate(data, "U1")["review"]) is refused
    other = made("STM32H743ZITx", *pot("PA0"))
    assert other["board"] is None and "No board adapter for STM32H743ZITx" in other["review"]
