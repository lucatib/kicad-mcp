"""cm_adc for every family, run on this computer against plain memory in place of the chip's registers.

The peripheral pages are mapped at the chip's own addresses and cm_wait_us plays the hardware, setting and
clearing the status flags. This shows which channel each pin selects and that the flags waited for are the
ones listed here. It cannot show that a real converter behaves so.
"""
import shutil
import subprocess
import sys

import pytest

from kicad_mcp import cortex, cortex_boards as boards

PROGRAM = r"""
#include <stdio.h>
#include <sys/mman.h>
%(board)s
void cm_wait_us(unsigned us) {
    (void)us;
%(hardware)s
}
int main(void) {
    static const struct { uintptr_t at, size; } pages[] = {
        {0x00806000, 0x1000}, {0x40000000, 0x200000}, {0x41004000, 0x1000}, {0x42000000, 0x10000},
        {0x48000000, 0x2000}, {0x50000000, 0x60000}, {0xD0000000, 0x1000}};
    for (unsigned i = 0; i < sizeof pages/sizeof *pages; ++i)
        if (mmap((void *)pages[i].at, pages[i].size, PROT_READ | PROT_WRITE,
                 MAP_PRIVATE | MAP_ANONYMOUS | MAP_FIXED_NOREPLACE | MAP_NORESERVE, -1, 0) != (void *)pages[i].at)
            return 2;
    cm_wait_us(0);              /* data registers hold their value from the start */
%(checks)s
    return 0;
}
"""


def on(address, bits):
    return f"    REG({address:#x}) |= {bits:#x}u;"


def off(address, bits):
    return f"    REG({address:#x}) &= ~{bits:#x}u;"


def modern(adc):   # F30x, G4, L4: calibration ends, ADRDY and EOC come up, the data is there
    return [off(adc + 8, 1 << 31), on(adc, 1 | 1 << 2), on(adc + 0x40, 0xABC)]


CLASSIC = [off(0x40012408, 1 << 2 | 1 << 3), on(0x40012400, 2), on(0x4001244C, 0xABC)]
F4 = [on(0x40012000, 2), on(0x4001204C, 0xABC)]
L0_STYLE = [off(0x40012408, 1 << 31), on(0x40012400, 1 | 1 << 2), on(0x40012440, 0xABC)]
NRF = [on(0x40007100, 1), on(0x40007104, 1), on(0x40007114, 1)]
RP2040 = [on(0x4000C008, 1), on(0x4004C000, 1 << 8), on(0x4004C004, 0xABC)]
RP2350 = [on(0x40020008, 1), on(0x400A0000, 1 << 8), on(0x400A0004, 0xABC)]

# part: what the hardware does, {pin: (register, mask, value the pin's channel leaves there)}, pins with none
CASES = {
    "STM32F030R8Tx": (L0_STYLE, {"PA1": (0x40012428, ~0, 1 << 1), "PC5": (0x40012428, ~0, 1 << 15)}, ["PA8"]),
    "STM32F103C8Tx": (CLASSIC, {"PA0": (0x40012434, ~0, 0), "PB1": (0x40012434, ~0, 9)}, ["PB2"]),
    "STM32F373CCTx": (CLASSIC, {"PA7": (0x40012434, ~0, 7), "PC0": (0x40012434, ~0, 10)}, ["PB2"]),
    "STM32F301C8Tx": (modern(0x50000000), {"PA4": (0x50000030, ~0, 5 << 6), "PA7": (0x50000030, ~0, 15 << 6)}, ["PA5"]),
    "STM32F303C8Tx": (modern(0x50000000) + modern(0x50000100),
                      {"PB0": (0x50000030, ~0, 11 << 6), "PB12": (0x50000130, ~0, 13 << 6)}, ["PB11"]),
    "STM32F302CCTx": (modern(0x50000000) + modern(0x50000100),
                      {"PA4": (0x50000130, ~0, 1 << 6), "PA1": (0x50000030, ~0, 2 << 6)}, ["PB0", "PB11"]),
    "STM32F303VETx": (modern(0x50000000) + modern(0x50000100), {"PB11": (0x50000030, ~0, 14 << 6)}, ["PB13"]),
    "STM32F303VCTx": (modern(0x50000000) + modern(0x50000100),
                      {"PA0": (0x50000030, ~0, 1 << 6), "PA4": (0x50000130, ~0, 1 << 6),
                       "PC5": (0x50000130, ~0, 11 << 6)}, ["PA8"]),
    "STM32F401RETx": (F4, {"PB1": (0x40012034, ~0, 9), "PC5": (0x40012034, ~0, 15)}, ["PA8"]),
    "STM32F746ZGTx": (F4, {"PA3": (0x40012034, ~0, 3)}, ["PF3"]),
    "STM32G031K8Tx": (L0_STYLE + [on(0x40012400, 1 << 13)], {"PB7": (0x40012428, ~0, 1 << 11)}, ["PA8"]),
    "STM32G071RBIx": (L0_STYLE + [on(0x40012400, 1 << 13)],
                      {"PA0": (0x40012428, ~0, 1), "PB11": (0x40012428, ~0, 1 << 15),
                       "PC4": (0x40012428, ~0, 1 << 17)}, ["PA8", "PB7"]),
    "STM32G431RBTx": (modern(0x50000000) + modern(0x50000100),
                      {"PB0": (0x50000030, ~0, 15 << 6), "PA4": (0x50000130, ~0, 17 << 6)}, ["PA8"]),
    "STM32L475VGTx": (modern(0x50040000),
                      {"PA0": (0x50040030, ~0, 5 << 6), "PC0": (0x50040030, ~0, 1 << 6)}, ["PB2"]),
    "nRF52832-QFxx": (NRF, {"P0.02": (0x40007510, ~0, 1), "P0.31": (0x40007510, ~0, 8)}, ["P0.06"]),
    "LPC1768FBD100": ([on(0x40034004, 1 << 31 | 0xABC << 4)],
                      {"P0[23]": (0x40034000, 0xFF, 1), "P0[2]": (0x40034000, 0xFF, 1 << 7),
                       "P1[31]": (0x40034000, 0xFF, 1 << 5)}, ["P0[4]"]),
    "MKL25Z128VFM4": ([on(0x4003B000, 1 << 7), on(0x4003B010, 0xABC)],
                      {"PTB0": (0x4003B000, 31, 8), "PTD5": (0x4003B000, 31, 6), "PTE20": (0x4003B000, 31, 0)},
                      ["PTA1"]),
    "ATSAMD21G18A-A": ([on(0x42004018, 1), on(0x4200401A, 0xABC)],
                       {"PA02": (0x42004010, 31, 0), "PB08": (0x42004010, 31, 2), "PA11": (0x42004010, 31, 19)},
                       ["PA12"]),
    "RP2040": (RP2040, {"GPIO26": (0x4004C000, 15 << 12, 0), "GPIO29": (0x4004C000, 15 << 12, 3 << 12)}, ["GPIO25"]),
    "RP2350A": (RP2350, {"GPIO28": (0x400A0000, 15 << 12, 2 << 12)}, ["GPIO40"]),
    "RP2350B": (RP2350, {"GPIO47": (0x400A0000, 15 << 12, 7 << 12)}, ["GPIO26"]),
    "EFM32G230F128G-E-QFN64": ([on(0x40002008, 1 << 16), on(0x40002024, 0xABC)],
                               {"PD0": (0x4000200C, 15 << 8, 0), "PD7": (0x4000200C, 15 << 8, 7 << 8)}, ["PA0"]),
}


def number(name):
    _, bank, bit = cortex.pin(name)
    return bank * 32 + bit


@pytest.mark.skipif(not sys.platform.startswith("linux") or not shutil.which("gcc"), reason="needs gcc on Linux")
@pytest.mark.parametrize("part", CASES)
def test_each_pin_selects_its_channel(tmp_path, part):
    hardware, pins, without = CASES[part]
    board = boards.adapter(part)["files"]["board.c"].split(boards.BUS)[0]
    # The nRF52 result arrives by DMA into RAM, which nothing here plays: it reads 0.
    expected = 0 if part.startswith("nRF") else 0xABC
    checks = []
    for name, (register, mask, value) in pins.items():
        checks.append(f'    {{ int got = cm_adc({number(name)}u); uint32_t set = REG({register:#x}) & {mask & 0xFFFFFFFF:#x}u;\n'
                      f'      if (got != {expected} || set != {value:#x}u) printf("{name}: read %d, register %#x\\n", got, set); }}')
    checks += [f'    if (cm_adc({number(name)}u) != -1) puts("{name} should have no channel");' for name in without]
    source = tmp_path / "adc.c"
    source.write_text(PROGRAM % {"board": board, "hardware": "\n".join(hardware), "checks": "\n".join(checks)})
    program = tmp_path / "adc"
    built = subprocess.run(["gcc", "-std=gnu11", "-O1", "-w", str(source), "-o", str(program)],
                           capture_output=True, text=True)
    assert built.returncode == 0, built.stderr
    done = subprocess.run([str(program)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 0 and not done.stdout, f"{done.returncode} {done.stdout}"


def test_a_program_can_bring_its_own():
    assert "__attribute__((weak)) int cm_adc(" in boards.adapter("RP2040")["files"]["board.c"]
