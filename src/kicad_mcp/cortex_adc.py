"""cm_adc for each Cortex-M board adapter: which pins have a channel, and how one conversion is made.

Pins are logical numbers (bank*32 + bit), as in the rest of the board code. Every cm_adc
returns 0-4095 for 0 V to the supply, or -1, and is weak so that a program can bring its own.
Register addresses and bits come from the vendors' SVD files and register crates, and the
channel of each pin from KiCad's symbols or the vendors' HALs.
"""

PA, PB, PC, PD, PE = (32 * bank for bank in range(5))
ADC2 = 32   # added to a channel that belongs to the second converter


def channels(*runs):
    """{pin: channel} from runs of (first pin, how many, first channel)."""
    return {pin + i: channel + i for pin, count, channel in runs for i in range(count)}


# STM32 F0, F1, F37x, F4, F7: the same sixteen inputs
STM32_PINS = channels((PA, 8, 0), (PB, 2, 8), (PC, 6, 10))
F30_SINGLE_PINS = channels((PA, 5, 1), (PA + 6, 1, 10), (PA + 7, 1, 15), (PB, 2, 11), (PB + 11, 1, 14),
                           (PB + 13, 1, 13), (PC, 4, 6))
F30_DUAL_PINS = channels((PA, 4, 1), (PB, 2, 11), (PB + 13, 1, 13), (PC, 4, 6),
                         (PA + 4, 4, ADC2 + 1), (PB + 2, 1, ADC2 + 12), (PB + 12, 1, ADC2 + 13),
                         (PB + 14, 2, ADC2 + 14), (PC + 4, 1, ADC2 + 5), (PC + 5, 1, ADC2 + 11))
# F302 and F303 of 128K and more: PB0, PB1 and PB13 moved to ADC3, which is not used here
F30_LARGE_PINS = channels((PA, 4, 1), (PC, 4, 6), (PA + 4, 4, ADC2 + 1), (PB + 2, 1, ADC2 + 12),
                          (PC + 4, 1, ADC2 + 5), (PC + 5, 1, ADC2 + 11))
F30_XL_PINS = {**F30_LARGE_PINS, **channels((PB + 11, 1, 14))}   # 384K and 512K
G0_PINS = channels((PA, 8, 0), (PB, 3, 8), (PB + 10, 1, 11), (PB + 11, 2, 15), (PC + 4, 2, 17))
G0_SMALL_PINS = {**G0_PINS, **channels((PB + 7, 1, 11))}          # packages that bond PB7 and not PB10
G4_PINS = channels((PA, 4, 1), (PB, 1, 15), (PB + 1, 1, 12), (PB + 11, 1, 14), (PB + 12, 1, 11), (PB + 14, 1, 5),
                   (PC, 4, 6), (PA + 4, 1, ADC2 + 17), (PA + 5, 1, ADC2 + 13), (PA + 6, 2, ADC2 + 3),
                   (PB + 2, 1, ADC2 + 12), (PB + 15, 1, ADC2 + 15), (PC + 4, 1, ADC2 + 5), (PC + 5, 1, ADC2 + 11))
L4_PINS = channels((PC, 4, 1), (PA, 8, 5), (PC + 4, 2, 13), (PB, 2, 15))
NRF52_PINS = channels((2, 4, 0), (28, 4, 4))                       # AIN0-7
LPC17_PINS = channels((2, 1, 7), (3, 1, 6), (23, 4, 0), (32 + 30, 2, 4))
# KL25: +32 marks the "b" input of a channel, chosen by CFG2 MUXSEL
KL25_PINS = channels((PE + 20, 1, 0), (PE + 21, 1, 4), (PE + 22, 1, 3), (PE + 23, 1, 7), (PE + 29, 1, 32 + 4),
                     (PE + 30, 1, 23), (PB, 2, 8), (PB + 2, 2, 12), (PC, 2, 14), (PC + 2, 1, 11),
                     (PD + 1, 1, 32 + 5), (PD + 5, 2, 32 + 6))
SAMD21_PINS = channels((PA + 2, 2, 0), (PB + 8, 2, 2), (PA + 4, 4, 4), (PB, 8, 8), (PA + 8, 4, 16))
RP2_PINS = channels((26, 4, 0))
RP2350B_PINS = channels((40, 8, 0))
EFM32G_PINS = channels((PD, 8, 0))

_WAIT = """static int adc_wait(uint32_t reg, uint32_t mask, uint32_t value) {   /* about 1 ms at most */
    for (unsigned i = 0; i < 1000; ++i) {
        if ((REG(reg) & mask) == value) return 0;
        cm_wait_us(1);
    }
    return -1;
}
"""

_OPEN = """__attribute__((weak)) int cm_adc(unsigned pin) {     /* 0-4095 of the supply, -1 without a channel */
    int channel = adc_channel(pin);
    if (channel < 0) return -1;
"""


def code(pins, body, helpers=""):
    rows = ", ".join(f"{{{pin}, {channel}}}" for pin, channel in sorted(pins.items()))
    return (f"static const uint8_t adc_pins[][2] = {{   /* logical pin, channel */\n    {rows}}};\n"
            "static int adc_channel(unsigned pin) {\n"
            "    for (unsigned i = 0; i < sizeof adc_pins/sizeof *adc_pins; ++i)\n"
            "        if (adc_pins[i][0] == pin) return adc_pins[i][1];\n"
            "    return -1;\n}\n" + (_WAIT if "adc_wait(" in helpers + body else "") + helpers + _OPEN + body + "}\n")


STM32F4 = """    mode(pin, 3, 0);
    REG(0x40023844) |= 1u << 8;                       /* ADC1 clock */
    (void)REG(0x40023844);
    REG(0x4001200C) = 0x07FFFFFF;                     /* longest sampling time, for high impedances */
    REG(0x40012010) = 0x3FFFFFFF;
    REG(0x40012034) = (uint32_t)channel;
    REG(0x40012008) = 1u;
    cm_wait_us(5);
    REG(0x40012000) = 0;
    REG(0x40012008) = 1u | 1u << 30;
    if (adc_wait(0x40012000, 2u, 2u)) return -1;
    return (int)(REG(0x4001204C) & 0xFFFu);
"""

# F1 and F37x
_CLASSIC = """    REG(0x40021018) |= 1u << 9;                       /* ADC1 clock: PCLK2/2 */
    (void)REG(0x40021018);
    if (!(REG(0x40012408) & 1u << 20)) {              /* first use: power up and calibrate */
        REG(0x40012408) = 1u;
        cm_wait_us(2);
        REG(0x40012408) |= 1u << 3;
        if (adc_wait(0x40012408, 1u << 3, 0)) return -1;
        REG(0x40012408) |= 1u << 2;
        if (adc_wait(0x40012408, 1u << 2, 0)) return -1;
        REG(0x40012408) |= 7u << 17 | 1u << 20;       /* conversions start by SWSTART */
    }
    REG(0x4001240C) = 0x00FFFFFF;                     /* longest sampling time */
    REG(0x40012410) = 0x3FFFFFFF;
    REG(0x40012434) = (uint32_t)channel;
    REG(0x40012400) = 0;
    REG(0x40012408) |= 1u << 22;
    if (adc_wait(0x40012400, 2u, 2u)) return -1;
    return (int)(REG(0x4001244C) & 0xFFFu);
"""
STM32F1 = "    mode(pin, 0);                                     /* analog */\n" + _CLASSIC
STM32F37 = "    mode(pin, 3, 0);\n" + _CLASSIC

STM32F0 = """    mode(pin, 3, 0);
    REG(0x40021018) |= 1u << 9;                       /* ADC clock */
    (void)REG(0x40021018);
    if (!(REG(0x40012408) & 1u)) {                    /* first use: calibrate and enable */
        REG(0x40012410) = 1u << 30;                   /* PCLK/2, so HSI14 is not needed */
        REG(0x40012408) = 1u << 31;
        if (adc_wait(0x40012408, 1u << 31, 0)) return -1;
        cm_wait_us(2);
        REG(0x40012400) = 1u;
        REG(0x40012408) = 1u;
        if (adc_wait(0x40012400, 1u, 1u)) return -1;
    }
    REG(0x40012414) = 7u;                             /* longest sampling time */
    REG(0x40012428) = 1u << channel;
    REG(0x40012400) = 0xCu;
    REG(0x40012408) |= 1u << 2;
    if (adc_wait(0x40012400, 1u << 2, 1u << 2)) return -1;
    return (int)(REG(0x40012440) & 0xFFFu);
"""

STM32G0 = """    mode(pin, 3, 0);
    REG(0x40021040) |= 1u << 20;                      /* ADC clock */
    (void)REG(0x40021040);
    if (!(REG(0x40012408) & 1u)) {                    /* first use: regulator, calibration, enable */
        REG(0x40012410) = 1u << 30;                   /* PCLK/2 */
        REG(0x40012408) = 1u << 28;
        cm_wait_us(20);
        REG(0x40012408) |= 1u << 31;
        if (adc_wait(0x40012408, 1u << 31, 0)) return -1;
        cm_wait_us(2);
        REG(0x40012400) = 1u;
        REG(0x40012408) |= 1u;
        if (adc_wait(0x40012400, 1u, 1u)) return -1;
    }
    REG(0x40012414) = 7u;                             /* longest sampling time */
    REG(0x40012400) = 1u << 13;
    REG(0x40012428) = 1u << channel;
    (void)adc_wait(0x40012400, 1u << 13, 1u << 13);   /* channel selection taken over */
    REG(0x40012400) = 0xCu;
    REG(0x40012408) |= 1u << 2;
    if (adc_wait(0x40012400, 1u << 2, 1u << 2)) return -1;
    return (int)(REG(0x40012440) & 0xFFFu);
"""


def _sar(regulator):
    """The converter F30x, G4 and L4 share: `regulator` powers its supply on first use."""
    return """static int adc_convert(uint32_t adc, unsigned channel) {
    if (!(REG(adc + 8u) & 1u)) {                      /* first use: regulator, calibration, enable */
""" + regulator + """        REG(adc + 8u) |= 1u << 31;
        if (adc_wait(adc + 8u, 1u << 31, 0)) return -1;
        cm_wait_us(2);
        REG(adc) = 1u;
        REG(adc + 8u) |= 1u;
        if (adc_wait(adc, 1u, 1u)) return -1;
    }
    REG(adc + 0x14u) = 0x3FFFFFFF;                    /* longest sampling time */
    REG(adc + 0x18u) = 0x07FFFFFF;
    REG(adc + 0x30u) = channel << 6;
    REG(adc) = 0xCu;
    REG(adc + 8u) |= 1u << 2;
    if (adc_wait(adc, 1u << 2, 1u << 2)) return -1;
    return (int)(REG(adc + 0x40u) & 0xFFFu);
}
"""


F30_HELPERS = _sar("""        REG(adc + 8u) &= ~(3u << 28);
        REG(adc + 8u) |= 1u << 28;
        cm_wait_us(10);
""")
DEEP_HELPERS = _sar("""        REG(adc + 8u) &= ~(1u << 29);                 /* leave deep power-down */
        REG(adc + 8u) |= 1u << 28;
        cm_wait_us(20);
""")
_BOTH = """    return adc_convert(0x50000000u + (unsigned)channel/32u*0x100u, (unsigned)channel%32u);
"""
STM32F30 = """    mode(pin, 3, 0);
    REG(0x40021014) |= 1u << 28;                      /* ADC1 and ADC2 clock */
    (void)REG(0x40021014);
    REG(0x50000308) |= 1u << 16;                      /* clocked by HCLK */
""" + _BOTH
STM32G4 = """    mode(pin, 3, 0);
    REG(0x4002104C) |= 1u << 13;                      /* ADC1 and ADC2 clock */
    (void)REG(0x4002104C);
    REG(0x50000308) |= 1u << 16;                      /* clocked by HCLK */
""" + _BOTH
STM32L4 = """    mode(pin, 3, 0);
    REG(port(pin) + 0x2C) |= 1u << pin%32u;           /* analog switch: L47x, L48x, L49x, L4Ax */
    REG(0x4002104C) |= 1u << 13;                      /* ADC clock */
    (void)REG(0x4002104C);
    REG(0x50040308) |= 1u << 16;                      /* clocked by HCLK */
    return adc_convert(0x50040000u, (unsigned)channel);
"""

NRF52 = """    static volatile int16_t sample;
    int result = -1;
    REG(0x50000700u + pin*4u) = 1u << 1;              /* input buffer off, no pull */
    REG(0x400075F0) = 2;                              /* 12 bits */
    REG(0x40007500) = 1;
    REG(0x40007510) = (uint32_t)channel + 1u;
    REG(0x40007514) = 0;
    REG(0x40007518) = 2u << 8 | 1u << 12 | 5u << 16;  /* gain 1/4 of VDD/4, 40 us */
    REG(0x4000762C) = (uint32_t)(uintptr_t)&sample;
    REG(0x40007630) = 1;
    REG(0x40007100) = 0;
    REG(0x40007104) = 0;
    REG(0x40007114) = 0;
    REG(0x40007000) = 1;
    if (!adc_wait(0x40007100, 1u, 1u)) {
        REG(0x40007004) = 1;
        if (!adc_wait(0x40007104, 1u, 1u)) result = sample < 0 ? 0 : sample > 4095 ? 4095 : sample;
    }
    REG(0x40007008) = 1;
    (void)adc_wait(0x40007114, 1u, 1u);
    REG(0x40007500) = 0;
    return result;
"""

LPC17 = """    uint32_t word = pin/32u*8u + pin%32u/16u*4u, on = 1u << channel | 1u << 21;
    unsigned shift = pin%16u*2u, function = pin < 4u ? 2u : pin < 32u ? 1u : 3u;
    REG(0x400FC0C4) |= 1u << 12;                      /* ADC power; its clock is CCLK/4 */
    REG(0x4002C000u + word) = (REG(0x4002C000u + word) & ~(3u << shift)) | function << shift;
    REG(0x4002C040u + word) = (REG(0x4002C040u + word) & ~(3u << shift)) | 2u << shift;   /* no pull */
    REG(0x40034000) = on;
    (void)REG(0x40034004);                            /* clears DONE */
    REG(0x40034000) = on | 1u << 24;
    for (unsigned i = 0; i < 1000; ++i) {
        uint32_t data = REG(0x40034004);              /* reading clears DONE, so read once */
        if (data >> 31) return (int)(data >> 4 & 0xFFFu);
        cm_wait_us(1);
    }
    return -1;
"""

KL25 = """    pad(pin, 0);                                      /* analog */
    REG(0x4004803C) |= 1u << 27;                      /* ADC0 clock */
    REG(0x4003B008) = 2u << 5 | 1u << 4 | 1u << 2;    /* bus clock/4, long sample, 12 bits */
    REG(0x4003B00C) = (unsigned)channel/32u << 4;     /* the "b" inputs */
    REG(0x4003B000) = (unsigned)channel%32u;
    if (adc_wait(0x4003B000, 1u << 7, 1u << 7)) return -1;
    return (int)(REG(0x4003B010) & 0xFFFu);
"""

SAMD21_HELPERS = """#define REG8(address) (*(volatile uint8_t *)(uintptr_t)(address))
#define REG16(address) (*(volatile uint16_t *)(uintptr_t)(address))
static void adc_sync(uint32_t status) {
    for (unsigned i = 0; i < 1000 && (REG8(status) & 0x80u); ++i) cm_wait_us(1);
}
"""
SAMD21 = """    uint32_t mux = port(pin) + 0x30u + pin%32u/2u;
    pad(pin, 1);                                      /* to the peripheral, input buffer off */
    REG8(mux) = pin%2u ? (REG8(mux) & 0x0Fu) | 0x10u : (REG8(mux) & 0xF0u) | 0x01u;   /* B: analog */
    REG(0x40000420) |= 1u << 16;                      /* ADC bus clock */
    REG16(0x40000C02) = 1u << 14 | 30u;               /* GCLK0, 8 MHz, to the ADC */
    adc_sync(0x40000C01);
    if (!(REG8(0x42004000) & 2u)) {                   /* first use: factory calibration, enable */
        uint32_t low = REG(0x00806020), high = REG(0x00806024);
        REG16(0x42004028) = (uint16_t)(((low >> 27 | high << 5) & 0xFFu) | (high >> 3 & 7u) << 8);
        REG8(0x42004001) = 2;                         /* reference: half the supply, gain 1/2 */
        REG8(0x42004003) = 63;                        /* longest sampling time */
        REG16(0x42004004) = 0;                        /* clock/4, 12 bits */
        adc_sync(0x42004019);
        REG8(0x42004000) = 2;
        adc_sync(0x42004019);
    }
    REG(0x42004010) = 0xFu << 24 | 0x18u << 8 | (uint32_t)channel;
    adc_sync(0x42004019);
    for (unsigned n = 0; n < 2; ++n) {                /* the first result after a change is dropped */
        REG8(0x42004018) = 1;
        REG8(0x4200400C) = 2;
        adc_sync(0x42004019);
        unsigned i = 0;
        for (; i < 1000 && !(REG8(0x42004018) & 1u); ++i) cm_wait_us(1);
        if (i == 1000) return -1;
        (void)REG16(0x4200401A);
    }
    return (int)(REG16(0x4200401A) & 0xFFFu);
"""

RP2 = """    REG(PADS + 4u + pin*4u) = 1u << 7;                /* output and input off, no pulls */
    REG(IO_BANK + 4u + pin*8u) = 31u;                 /* no digital function */
    REG(RESETS) &= ~1u;
    until_set(RESETS + 8u, 1u);
    REG(CLOCKS + ADC_CLOCK) = 3u << 5 | 1u << 11;     /* clk_adc from the 12 MHz crystal */
    REG(ADC_BASE) = 1u;
    if (adc_wait(ADC_BASE, 1u << 8, 1u << 8)) return -1;
    REG(ADC_BASE) = 1u | (uint32_t)channel << 12 | 1u << 2;
    cm_wait_us(1);
    if (adc_wait(ADC_BASE, 1u << 8, 1u << 8)) return -1;
    return (int)(REG(ADC_BASE + 4u) & 0xFFFu);
"""

EFM32G = """    mode(pin, 0);                                     /* pin disabled: analog */
    REG(0x400C8044) |= 1u << 14;                      /* ADC0 clock */
    REG(0x40002000) = 13u << 16 | 1u << 8;            /* 1 us timebase, ADC clock 7 MHz */
    REG(0x4000200C) = 8u << 20 | 2u << 16 | (uint32_t)channel << 8;   /* 256 cycles, supply as reference */
    REG(0x40002004) = 1u;
    if (adc_wait(0x40002008, 1u << 16, 1u << 16)) return -1;
    return (int)(REG(0x40002024) & 0xFFFu);
"""
