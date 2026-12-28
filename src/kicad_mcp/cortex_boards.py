"""Complete bare-metal board adapters for the Cortex-M diagnostics: clocks, GPIO, buses, startup, linker script.

Register addresses come from the vendors' device headers and SVD files. Nothing
here needs a vendor SDK: GCC ARM builds diagnostics.c and board.c into an image.
"""
import re
from dataclasses import dataclass

from . import cortex_adc as adc

BOOT2_SOURCE = """/* RP2040 second stage: plain 03h flash reads at clk_sys/4, then the program at 0x10000100. */
.syntax unified
.cpu cortex-m0plus
.thumb
.text
    ldr r3, =0x18000000     @ XIP_SSI
    movs r1, #0
    str r1, [r3, #8]        @ SSIENR: off while it is set up
    movs r1, #4
    str r1, [r3, #0x14]     @ BAUDR
    ldr r1, =0x001F0300
    str r1, [r3, #0]        @ CTRLR0: 32-bit frames, EEPROM read
    ldr r1, =0x03000218
    movs r0, #0xF4
    str r1, [r3, r0]        @ SPI_CTRLR0: command 03h, 24-bit address
    movs r1, #0
    str r1, [r3, #4]        @ CTRLR1: one word each time
    movs r1, #1
    str r1, [r3, #8]
    ldr r0, =0x10000100
    ldr r1, =0xE000ED08     @ VTOR
    str r0, [r1]
    ldmia r0, {r0, r1}
    msr msp, r0
    bx r1
"""
# BOOT2_SOURCE assembled and zero-padded, then the CRC-32/MPEG-2 the boot ROM checks.
BOOT2 = (
    0x21004B0A, 0x21046099, 0x49096159, 0x49096019, 0x501920F4, 0x60592100,
    0x60992101, 0x49074806, 0xC8036008, 0x8808F380, 0x00004708, 0x18000000,
    0x001F0300, 0x03000218, 0x10000100, 0xE000ED08,
    *(0,) * 47, 0x49C54CD5)

CLAIM = """static uint32_t port(unsigned pin) {
    REG(GPIO_CLOCK) |= 1u << (GPIO_CLOCK_BIT + pin/32u);
    (void)REG(GPIO_CLOCK);
    return GPIO_BASE + pin/32u*0x400u;
}
"""

STM32 = CLAIM + """static void mode(unsigned pin, unsigned moder, unsigned pull) {
    uint32_t gpio = port(pin);
    unsigned shift = pin%32u*2u;
    REG(gpio + 0x0C) = (REG(gpio + 0x0C) & ~(3u << shift)) | pull << shift;
    REG(gpio) = (REG(gpio) & ~(3u << shift)) | moder << shift;
}
void cm_write(unsigned pin, int value) { REG(port(pin) + 0x18) = 1u << (pin%32u + (value ? 0u : 16u)); }
void cm_output(unsigned pin, int initial) { cm_write(pin, initial); mode(pin, 1, 0); }
void cm_input_pullup(unsigned pin) { mode(pin, 0, 1); }
int cm_read(unsigned pin) { return REG(port(pin) + 0x10) >> pin%32u & 1u; }
"""

STM32F1 = CLAIM + """static void mode(unsigned pin, uint32_t bits) {
    uint32_t reg = port(pin) + (pin%32u >= 8u ? 4u : 0u);
    unsigned shift = pin%8u*4u;
    REG(reg) = (REG(reg) & ~(15u << shift)) | bits << shift;
}
void cm_write(unsigned pin, int value) { REG(port(pin) + 0x10) = 1u << (pin%32u + (value ? 0u : 16u)); }
void cm_output(unsigned pin, int initial) { cm_write(pin, initial); mode(pin, 2); }
void cm_input_pullup(unsigned pin) { mode(pin, 4); cm_write(pin, 1); mode(pin, 8); }
int cm_read(unsigned pin) { return REG(port(pin) + 0x08) >> pin%32u & 1u; }
"""

F1_CLOCK = """static void board_clock(void) {
    REG(0x40021018) |= 1u;           /* AFIO clock */
    (void)REG(0x40021018);
    REG(0x40010004) = 2u << 24;      /* free PA15, PB3 and PB4 from JTAG; SWD stays */
}
"""

L4_CLOCK = """static void board_clock(void) {
    REG(0x40021000) = (REG(0x40021000) & ~(15u << 4)) | 8u << 4 | 1u << 3;   /* MSI 4 -> 16 MHz */
}
"""

NRF52 = """static uint32_t port(unsigned pin) { return 0x50000000u + pin/32u*0x300u; }
void cm_write(unsigned pin, int value) { REG(port(pin) + (value ? 0x508u : 0x50Cu)) = 1u << pin%32u; }
void cm_output(unsigned pin, int initial) {
    cm_write(pin, initial);
    REG(port(pin) + 0x700u + pin%32u*4u) = 1u;
}
void cm_input_pullup(unsigned pin) { REG(port(pin) + 0x700u + pin%32u*4u) = 3u << 2; }
int cm_read(unsigned pin) { return REG(port(pin) + 0x510u) >> pin%32u & 1u; }
"""

LPC17 = """static uint32_t port(unsigned pin) { return 0x2009C000u + pin/32u*0x20u; }
static void field(uint32_t base, unsigned pin) {    /* 0 = GPIO in PINSEL, pull-up in PINMODE */
    REG(base + pin/32u*8u + pin%32u/16u*4u) &= ~(3u << pin%16u*2u);
}
void cm_write(unsigned pin, int value) { REG(port(pin) + (value ? 0x18u : 0x1Cu)) = 1u << pin%32u; }
void cm_output(unsigned pin, int initial) {
    field(0x4002C000u, pin);
    cm_write(pin, initial);
    REG(port(pin)) |= 1u << pin%32u;
}
void cm_input_pullup(unsigned pin) {
    REG(port(pin)) &= ~(1u << pin%32u);
    field(0x4002C000u, pin);
    field(0x4002C040u, pin);
}
int cm_read(unsigned pin) { return REG(port(pin) + 0x14u) >> pin%32u & 1u; }
"""

KL25 = """static uint32_t port(unsigned pin) { return 0x400FF000u + pin/32u*0x40u; }
static void pad(unsigned pin, uint32_t control) {
    REG(0x40048038) |= 1u << (9u + pin/32u);
    REG(0x40049000u + pin/32u*0x1000u + pin%32u*4u) = control;
}
void cm_write(unsigned pin, int value) { REG(port(pin) + (value ? 4u : 8u)) = 1u << pin%32u; }
void cm_output(unsigned pin, int initial) {
    cm_write(pin, initial);
    REG(port(pin) + 0x14u) |= 1u << pin%32u;
    pad(pin, 1u << 8);
}
void cm_input_pullup(unsigned pin) {
    REG(port(pin) + 0x14u) &= ~(1u << pin%32u);
    pad(pin, 1u << 8 | 3u);
}
int cm_read(unsigned pin) { return REG(port(pin) + 0x10u) >> pin%32u & 1u; }
static void board_clock(void) { REG(0x40048100) = 0; }   /* the watchdog starts enabled */
"""

SAMD21 = """static uint32_t port(unsigned pin) { return 0x41004400u + pin/32u*0x80u; }
static void pad(unsigned pin, uint8_t config) { *(volatile uint8_t *)(port(pin) + 0x40u + pin%32u) = config; }
void cm_write(unsigned pin, int value) { REG(port(pin) + (value ? 0x18u : 0x14u)) = 1u << pin%32u; }
void cm_output(unsigned pin, int initial) {
    cm_write(pin, initial);
    pad(pin, 2);
    REG(port(pin) + 0x08u) = 1u << pin%32u;
}
void cm_input_pullup(unsigned pin) {
    REG(port(pin) + 0x04u) = 1u << pin%32u;
    cm_write(pin, 1);
    pad(pin, 6);
}
int cm_read(unsigned pin) { return REG(port(pin) + 0x20u) >> pin%32u & 1u; }
static void board_clock(void) { REG(0x40000820) &= ~(3u << 8); }   /* OSC8M undivided */
"""

RP2 = """static void pad(unsigned pin, uint32_t config) {
    REG(PADS + 4u + pin*4u) = config;
    REG(IO_BANK + 4u + pin*8u) = 5u;                  /* SIO */
}
static void sio(uint32_t offset, unsigned pin) { REG(0xD0000000u + offset + pin/32u*4u) = 1u << pin%32u; }
void cm_write(unsigned pin, int value) { sio(value ? OUT_SET : OUT_CLR, pin); }
void cm_output(unsigned pin, int initial) { cm_write(pin, initial); sio(OE_SET, pin); pad(pin, 0x52); }
void cm_input_pullup(unsigned pin) { sio(OE_CLR, pin); pad(pin, 0x5A); }
int cm_read(unsigned pin) { return REG(0xD0000004u + pin/32u*4u) >> pin%32u & 1u; }
static void until_set(uint32_t reg, uint32_t mask) {
    for (unsigned i = 0; i < 1000000 && (REG(reg) & mask) != mask; ++i) { }
}
static void board_clock(void) {
    REG(RESETS) &= ~BANK0_RESETS;
    until_set(RESETS + 8u, BANK0_RESETS);
    REG(XOSC + 0x0C) = 47;                            /* 1 ms for a 12 MHz crystal */
    REG(XOSC) = 0xFABAA0;
    until_set(XOSC + 4u, 1u << 31);
    REG(CLOCKS + 0x30) = 2;                           /* clk_ref from the crystal */
    until_set(CLOCKS + 0x38, 1u << 2);
    REG(CLOCKS + 0x3C) &= ~1u;                        /* clk_sys from clk_ref */
    until_set(CLOCKS + 0x44, 1u);
}
"""

EFM32G = """static uint32_t port(unsigned pin) {
    REG(0x400C8044) |= 1u << 12;                      /* GPIO clock */
    return 0x40006000u + pin/32u*0x24u;
}
static void mode(unsigned pin, uint32_t value) {
    uint32_t reg = port(pin) + 4u + pin%32u/8u*4u;
    unsigned shift = pin%8u*4u;
    REG(reg) = (REG(reg) & ~(15u << shift)) | value << shift;
}
void cm_write(unsigned pin, int value) { REG(port(pin) + (value ? 0x10u : 0x14u)) = 1u << pin%32u; }
void cm_output(unsigned pin, int initial) { cm_write(pin, initial); mode(pin, 4); }
void cm_input_pullup(unsigned pin) { mode(pin, 1); cm_write(pin, 1); mode(pin, 2); }   /* DOUT picks the pull */
int cm_read(unsigned pin) { return REG(port(pin) + 0x1Cu) >> pin%32u & 1u; }
"""

NO_CLOCK = "static void board_clock(void) { }\n"
BUS = """#ifndef CM_TICKS
#define CM_TICKS() REG(0xE000E018)                    /* SysTick counts down, 24 bits */
#endif
struct timer { uint32_t last, spent; };
static void start(struct timer *t) { t->last = CM_TICKS(); t->spent = 0; }
static uint32_t spent(struct timer *t) {
    uint32_t now = CM_TICKS();
    t->spent += (t->last - now) & 0xFFFFFFu;
    t->last = now;
    return t->spent;
}
static void until(struct timer *t, uint32_t ticks) { while (spent(t) < ticks) { } }

void cm_wait_us(unsigned us) {
    struct timer t;
    start(&t);
    for (; us > 10000u; us -= 10000u) { until(&t, CM_HZ/100u); t.spent -= CM_HZ/100u; }
    until(&t, us*(uint32_t)(CM_HZ*256ull/1000000u) >> 8);
}

/* One servo. Its pulses are made while cm_sleep runs, so sleep often. */
static unsigned servo_pin, servo_period, servo_pulse, servo_due;
void cm_sleep(unsigned ms) {
    struct timer t;
    start(&t);
    while (ms--) {
        if (servo_pulse && (servo_due += 1000u) >= servo_period) {
            servo_due = 0;
            cm_write(servo_pin, 1);
            cm_wait_us(servo_pulse);
            cm_write(servo_pin, 0);
        }
        until(&t, CM_HZ/1000u);
        t.spent -= CM_HZ/1000u;
    }
}
int cm_pwm(unsigned pin, unsigned period_us, unsigned pulse_us) {
    if (period_us < 5000u || pulse_us > period_us/2u || (servo_pulse && pin != servo_pin)) return -1;
    cm_output(pin, 0);
    servo_pin = pin;
    servo_period = period_us;
    servo_pulse = pulse_us;
    return 0;
}

int cm_uart(unsigned tx, unsigned rx, unsigned baud, uint8_t *data, size_t length, int send) {
    uint32_t bit = baud ? (CM_HZ + baud/2u)/baud : 0;
    struct timer t;
    if (bit < 100u) return -1;                        /* too fast for software at this clock */
    if (send) {
        cm_output(tx, 1);
        start(&t);
        until(&t, bit);
        for (size_t i = 0; i < length; ++i) {
            unsigned frame = (data[i] | 0x100u) << 1;
            uint32_t end = 0;
            start(&t);
            for (; frame; frame >>= 1) { cm_write(tx, frame & 1); until(&t, end += bit); }
        }
        return 0;
    }
    cm_input_pullup(rx);
    for (size_t i = 0; i < length; ++i) {
        unsigned value = 0;
        start(&t);
        while (cm_read(rx)) if (spent(&t) > CM_HZ/10u) return -1;
        uint32_t sample = bit/2u;
        start(&t);
        for (unsigned k = 0; k < 8; ++k) { until(&t, sample += bit); value |= (unsigned)cm_read(rx) << k; }
        until(&t, sample += bit);
        if (!cm_read(rx)) return -1;
        data[i] = (uint8_t)value;
    }
    return 0;
}

int cm_spi(unsigned sck, unsigned miso, unsigned mosi, unsigned cs,
           const uint8_t *tx, uint8_t *rx, size_t count) {       /* mode 0, most significant bit first */
    cm_output(cs, 1);
    cm_output(sck, 0);
    cm_output(mosi, 1);
    cm_input_pullup(miso);
    cm_write(cs, 0);
    cm_wait_us(1);
    for (size_t i = 0; i < count; ++i) {
        unsigned out = tx ? tx[i] : 0xFFu, in = 0;
        for (int k = 7; k >= 0; --k) {
            cm_write(mosi, out >> k & 1u);
            cm_wait_us(1);
            in = in << 1 | (unsigned)cm_read(miso);
            cm_write(sck, 1);
            cm_wait_us(1);
            cm_write(sck, 0);
        }
        if (rx) rx[i] = (uint8_t)in;
    }
    cm_wait_us(1);
    cm_write(cs, 1);
    return 0;
}

/* I2C, 100 kHz at most. A line is pulled low or released, never driven high. */
static int i2c_clock(unsigned scl) {                  /* release SCL and let a slave stretch it */
    cm_input_pullup(scl);
    for (unsigned i = 0; i < 2000; ++i) {
        cm_wait_us(5);
        if (cm_read(scl)) return 0;
    }
    return -1;
}
static int i2c_bit(unsigned sda, unsigned scl, int out) {
    if (out) cm_input_pullup(sda); else cm_output(sda, 0);
    cm_wait_us(5);
    if (i2c_clock(scl)) return -1;
    int in = cm_read(sda);
    cm_output(scl, 0);
    return in;
}
static int i2c_start(unsigned sda, unsigned scl) {
    cm_input_pullup(sda);
    cm_wait_us(5);
    if (i2c_clock(scl) || !cm_read(sda)) return -1;
    cm_output(sda, 0);
    cm_wait_us(5);
    cm_output(scl, 0);
    return 0;
}
static int i2c_put(unsigned sda, unsigned scl, unsigned byte) {
    for (int k = 7; k >= 0; --k) if (i2c_bit(sda, scl, byte >> k & 1u) < 0) return -1;
    return i2c_bit(sda, scl, 1) == 0 ? 0 : -1;
}
static int i2c_run(unsigned sda, unsigned scl, unsigned address,
                   const uint8_t *tx, size_t nt, uint8_t *rx, size_t nr) {
    if (nt || !nr) {
        if (i2c_start(sda, scl) || i2c_put(sda, scl, address << 1)) return -1;
        while (nt--) if (i2c_put(sda, scl, *tx++)) return -1;
    }
    if (!nr) return 0;
    if (i2c_start(sda, scl) || i2c_put(sda, scl, address << 1 | 1u)) return -1;
    while (nr--) {
        unsigned value = 0;
        for (int k = 0; k < 8; ++k) {
            int in = i2c_bit(sda, scl, 1);
            if (in < 0) return -1;
            value = value << 1 | (unsigned)in;
        }
        *rx++ = (uint8_t)value;
        if (i2c_bit(sda, scl, nr == 0) < 0) return -1;
    }
    return 0;
}
int cm_i2c(unsigned sda, unsigned scl, unsigned address,
           const uint8_t *tx, size_t nt, uint8_t *rx, size_t nr) {
    int result = i2c_run(sda, scl, address, tx, nt, rx, nr);
    cm_output(sda, 0);
    cm_wait_us(5);
    if (i2c_clock(scl)) result = -1;
    cm_input_pullup(sda);
    cm_wait_us(5);
    return result;
}
"""

STARTUP = """extern uint32_t _estack, _sidata, _sdata, _edata, _sbss, _ebss;
void diagnostics_init(void);
void diagnostics_tick(void);

/* Define your own main to replace this one. */
__attribute__((weak)) int main(void) {
    diagnostics_init();
    for (;;) { diagnostics_tick(); cm_sleep(500); }
}
__attribute__((noreturn)) void Reset_Handler(void) {
    const uint32_t *from = &_sidata;
    for (volatile uint32_t *to = &_sdata; to < &_edata;) *to++ = *from++;
    for (volatile uint32_t *to = &_sbss; to < &_ebss;) *to++ = 0;
    board_clock();
    REG(0xE000E014) = 0xFFFFFF;                       /* SysTick: free-running on the core clock */
    REG(0xE000E018) = 0;
    REG(0xE000E010) = 5;
    main();
    for (;;) { }
}
void cm_fault(void) { for (;;) { } }
"""

VECTORS = """__attribute__((section(".vectors"), used)) static void *const vectors[16] = {
    &_estack, (void *)Reset_Handler, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, VECTOR7,
    (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault,
};
"""

LINKER = """/* {family}. Sizes fit the smallest part of the family: raise them for yours. */
MEMORY
{{
    FLASH (rx) : ORIGIN = {flash}, LENGTH = {flash_size}
    RAM (rw) : ORIGIN = {ram}, LENGTH = {ram_size}
}}
ENTRY(Reset_Handler)
_estack = ORIGIN(RAM) + LENGTH(RAM);
SECTIONS
{{
    .text : {{
{head}        *(.text* .rodata*)
        . = ALIGN(4);
    }} > FLASH
    .ARM.exidx : {{ *(.ARM.exidx*) }} > FLASH
    .data : {{ . = ALIGN(4); _sdata = .; *(.data*) . = ALIGN(4); _edata = .; }} > RAM AT > FLASH
    _sidata = LOADADDR(.data);
    .bss (NOLOAD) : {{ . = ALIGN(4); _sbss = .; *(.bss* COMMON) . = ALIGN(4); _ebss = .; }} > RAM
}}
"""
VECTORS_AT = "        KEEP(*(.vectors))\n"


@dataclass(frozen=True)
class Family:
    name: str
    part: str               # pattern of the symbol name
    cpu: str
    hz: int                 # core clock after board_clock
    flash: tuple
    ram: tuple
    gpio: str               # the GPIO primitives, with board_clock when the family needs one
    adc_pins: dict          # {logical pin: ADC channel}
    adc: str                # the body of cm_adc
    defines: tuple = ()
    adc_helpers: str = ""
    head: str = VECTORS_AT
    vector7: str = "0"
    extra: str = ""
    notes: str = ""


def _stm32(name, part, cpu, hz, ram, gpio_base, clock, bit, pins, body, *, flash="16K", gpio=STM32 + NO_CLOCK,
           helpers=""):
    return Family(name, part, cpu, hz, ("0x08000000", flash), ("0x20000000", ram), gpio, pins, body,
                  (("GPIO_BASE", gpio_base), ("GPIO_CLOCK", clock), ("GPIO_CLOCK_BIT", bit)), helpers)


def _rp2350(part, pins):
    return Family("RP2350", part, "m33", 12_000_000, ("0x10000000", "2M"), ("0x20000000", "512K"), RP2, pins, adc.RP2,
                  (("RESETS", "0x40020000u"), ("BANK0_RESETS", "(1u << 6 | 1u << 9)"), ("CLOCKS", "0x40010000u"),
                   ("IO_BANK", "0x40028000u"), ("PADS", "0x40038000u"), ("XOSC", "0x40048000u"), ("OUT_SET", "0x18u"),
                   ("OUT_CLR", "0x20u"), ("OE_SET", "0x38u"), ("OE_CLR", "0x40u"), ("ADC_BASE", "0x400A0000u"),
                   ("ADC_CLOCK", "0x6Cu")),
                  head=VECTORS_AT + "        /* image definition the boot ROM looks for: secure Arm program, vectors at ORIGIN */\n"
                                    "        LONG(0xFFFFDED3) LONG(0x10210142) LONG(0x203) LONG(ORIGIN(FLASH))\n"
                                    "        LONG(0x3FF) LONG(0) LONG(0xAB123579)\n", notes=CRYSTAL)


CRYSTAL = "Assumes the usual 12 MHz crystal. "
_F3 = ("m4", 8_000_000, "12K", "0x48000000u", "0x40021014u", "17u")
FAMILIES = (
    _stm32("STM32F0", "STM32F0", "m0", 8_000_000, "4K", "0x48000000u", "0x40021014u", "17u", adc.STM32_PINS, adc.STM32F0),
    _stm32("STM32F1", "STM32F1", "m3", 8_000_000, "4K", "0x40010800u", "0x40021018u", "2u", adc.STM32_PINS, adc.STM32F1,
           gpio=STM32F1 + F1_CLOCK),
    _stm32("STM32F3", r"STM32F37[38]", *_F3, adc.STM32_PINS, adc.STM32F37),
    _stm32("STM32F3", r"STM32F(30[12]|318)(?!\w_?[BCDE])", *_F3, adc.F30_SINGLE_PINS, adc.STM32F30, helpers=adc.F30_HELPERS),
    _stm32("STM32F3", r"STM32F30[23]\w_?[BC]|STM32F358", *_F3, adc.F30_LARGE_PINS, adc.STM32F30, helpers=adc.F30_HELPERS),
    _stm32("STM32F3", r"STM32F30[23]\w_?[DE]|STM32F398", *_F3, adc.F30_XL_PINS, adc.STM32F30, helpers=adc.F30_HELPERS),
    _stm32("STM32F3", "STM32F3", *_F3, adc.F30_DUAL_PINS, adc.STM32F30, helpers=adc.F30_HELPERS),
    _stm32("STM32F4", "STM32F4", "m4", 16_000_000, "32K", "0x40020000u", "0x40023830u", "0u", adc.STM32_PINS,
           adc.STM32F4, flash="64K"),
    _stm32("STM32F7", "STM32F7", "m7", 16_000_000, "64K", "0x40020000u", "0x40023830u", "0u", adc.STM32_PINS,
           adc.STM32F4, flash="64K"),
    _stm32("STM32G0", r"STM32G0[3456][01][FGJKY]", "m0plus", 16_000_000, "8K", "0x50000000u", "0x40021034u", "0u",
           adc.G0_SMALL_PINS, adc.STM32G0),
    _stm32("STM32G0", "STM32G0", "m0plus", 16_000_000, "8K", "0x50000000u", "0x40021034u", "0u", adc.G0_PINS,
           adc.STM32G0),
    _stm32("STM32G4", "STM32G4", "m4", 16_000_000, "16K", "0x48000000u", "0x4002104Cu", "0u", adc.G4_PINS,
           adc.STM32G4, flash="32K", helpers=adc.DEEP_HELPERS),
    _stm32("STM32L4", "STM32L4", "m4", 16_000_000, "32K", "0x48000000u", "0x4002104Cu", "0u", adc.L4_PINS,
           adc.STM32L4, flash="64K", gpio=STM32 + L4_CLOCK, helpers=adc.DEEP_HELPERS),
    Family("nRF52", r"NRF52\d{3}", "m4", 64_000_000, ("0x00000000", "192K"), ("0x20000000", "24K"), NRF52 + NO_CLOCK,
           adc.NRF52_PINS, adc.NRF52, notes="P0.09 and P0.10 are NFC pins until UICR.NFCPINS frees them. "),
    Family("LPC17xx", r"LPC17[56]\d", "m3", 4_000_000, ("0x00000000", "32K"), ("0x10000000", "8K"), LPC17 + NO_CLOCK,
           adc.LPC17_PINS, adc.LPC17,
           head=VECTORS_AT + "        . = 0x2FC; LONG(0xFFFFFFFF)   /* code read protection off */\n",
           vector7="&cm_checksum",
           extra="/* The boot ROM starts the program only when the first eight words add up to zero. */\n"
                 "extern uint32_t cm_checksum;\n"),
    Family("KL25Z", r"MKL25Z", "m0plus", 20_970_000, ("0x00000000", "32K"), ("0x20000000", "3K"), KL25,
           adc.KL25_PINS, adc.KL25,
           head=VECTORS_AT + "        . = 0x400; LONG(0xFFFFFFFF) LONG(0xFFFFFFFF) LONG(0xFFFFFFFF) LONG(0xFFFFFFFE)"
                             "   /* flash unsecured: other values can lock the chip */\n"),
    Family("SAMD21", r"ATSAMD21", "m0plus", 8_000_000, ("0x00000000", "32K"), ("0x20000000", "4K"), SAMD21,
           adc.SAMD21_PINS, adc.SAMD21, adc_helpers=adc.SAMD21_HELPERS,
           notes="Links at address 0: an Arduino-style bootloader needs a higher FLASH origin. "),
    Family("RP2040", r"RP2040", "m0plus", 12_000_000, ("0x10000000", "2M"), ("0x20000000", "256K"), RP2,
           adc.RP2_PINS, adc.RP2,
           (("RESETS", "0x4000C000u"), ("BANK0_RESETS", "(1u << 5 | 1u << 8)"), ("CLOCKS", "0x40008000u"),
            ("IO_BANK", "0x40014000u"), ("PADS", "0x4001C000u"), ("XOSC", "0x40024000u"), ("OUT_SET", "0x14u"),
            ("OUT_CLR", "0x18u"), ("OE_SET", "0x24u"), ("OE_CLR", "0x28u"), ("ADC_BASE", "0x4004C000u"),
            ("ADC_CLOCK", "0x60u")),
           head="        KEEP(*(.boot2))\n" + VECTORS_AT, extra="BOOT2", notes=CRYSTAL),
    _rp2350(r"RP235\dB", adc.RP2350B_PINS),
    _rp2350(r"RP235\d", adc.RP2_PINS),
    Family("EFM32G", r"EFM32G\d", "m3", 14_000_000, ("0x00000000", "16K"), ("0x20000000", "8K"), EFM32G + NO_CLOCK,
           adc.EFM32G_PINS, adc.EFM32G),
)


def _boot2():
    rows = (", ".join(f"0x{w:08X}" for w in BOOT2[i:i+6]) for i in range(0, 64, 6))
    return ("/* Second stage boot: 03h flash reads, then the vectors at 0x10000100. Last word is the CRC the ROM checks. */\n"
            '__attribute__((section(".boot2"), used)) static const uint32_t boot2[64] = {\n    '
            + ",\n    ".join(rows) + "\n};\n")


def adapter(part):
    """board.c, board.ld and GCC flags for the MCU called `part` in KiCad, or None when there is no adapter."""
    family = next((f for f in FAMILIES if re.match(f.part, part.upper())), None)
    if family is None:
        return None
    extra = _boot2() if family.extra == "BOOT2" else family.extra
    defines = "".join(f"#define {k} {v}\n" for k, v in (("CM_HZ", f"{family.hz}u"), *family.defines))
    code = "\n".join([
        f"/* Board adapter for {family.name}, bare metal: reset clock at {family.hz/1e6:g} MHz, software buses. C11. */\n"
        "#include <stdint.h>\n#include <stddef.h>\n" + defines
        + "#define REG(address) (*(volatile uint32_t *)(address))\n"
          "void cm_wait_us(unsigned us);\n",
        family.gpio, adc.code(family.adc_pins, family.adc, family.adc_helpers), BUS, STARTUP, extra + VECTORS.replace("VECTOR7", family.vector7)])
    link = LINKER.format(family=family.name, flash=family.flash[0], flash_size=family.flash[1], ram=family.ram[0],
                         ram_size=family.ram[1], head=family.head)
    if "cm_checksum" in family.vector7:
        link += "/* vectors 2 to 6 are the same handler */\nPROVIDE(cm_checksum = 0 - (_estack + (Reset_Handler | 1) + 5*(cm_fault | 1)));\n"
    flags = [f"-mcpu=cortex-{family.cpu}", "-mthumb", "-mfloat-abi=soft", "-std=c11", "-Os", "-Wall",
             "-ffunction-sections", "-Wl,--gc-sections", "-nostartfiles", "--specs=nano.specs"]
    return {"family": family.name, "clock_hz": family.hz, "files": {"board.c": code, "board.ld": link}, "flags": flags,
            "build": "arm-none-eabi-gcc " + " ".join(flags) + " -T board.ld diagnostics.c board.c -o firmware.elf",
            "max_baud": family.hz // 100, "adc_pins": frozenset(family.adc_pins), "notes": family.notes}
