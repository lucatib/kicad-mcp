/* Board adapter for STM32F4, bare metal: reset clock at 16 MHz, software buses. C11. */
#include <stdint.h>
#include <stddef.h>
#define CM_HZ 16000000u
#define GPIO_BASE 0x40020000u
#define GPIO_CLOCK 0x40023830u
#define GPIO_CLOCK_BIT 0u
#define REG(address) (*(volatile uint32_t *)(address))
void cm_wait_us(unsigned us);

static uint32_t port(unsigned pin) {
    REG(GPIO_CLOCK) |= 1u << (GPIO_CLOCK_BIT + pin/32u);
    (void)REG(GPIO_CLOCK);
    return GPIO_BASE + pin/32u*0x400u;
}
static void mode(unsigned pin, unsigned moder, unsigned pull) {
    uint32_t gpio = port(pin);
    unsigned shift = pin%32u*2u;
    REG(gpio + 0x0C) = (REG(gpio + 0x0C) & ~(3u << shift)) | pull << shift;
    REG(gpio) = (REG(gpio) & ~(3u << shift)) | moder << shift;
}
void cm_write(unsigned pin, int value) { REG(port(pin) + 0x18) = 1u << (pin%32u + (value ? 0u : 16u)); }
void cm_output(unsigned pin, int initial) { cm_write(pin, initial); mode(pin, 1, 0); }
void cm_input_pullup(unsigned pin) { mode(pin, 0, 1); }
int cm_read(unsigned pin) { return REG(port(pin) + 0x10) >> pin%32u & 1u; }
static void board_clock(void) { }

static const uint8_t adc_pins[][2] = {   /* logical pin, channel */
    {0, 0}, {1, 1}, {2, 2}, {3, 3}, {4, 4}, {5, 5}, {6, 6}, {7, 7}, {32, 8}, {33, 9}, {64, 10}, {65, 11}, {66, 12}, {67, 13}, {68, 14}, {69, 15}};
static int adc_channel(unsigned pin) {
    for (unsigned i = 0; i < sizeof adc_pins/sizeof *adc_pins; ++i)
        if (adc_pins[i][0] == pin) return adc_pins[i][1];
    return -1;
}
static int adc_wait(uint32_t reg, uint32_t mask, uint32_t value) {   /* about 1 ms at most */
    for (unsigned i = 0; i < 1000; ++i) {
        if ((REG(reg) & mask) == value) return 0;
        cm_wait_us(1);
    }
    return -1;
}
__attribute__((weak)) int cm_adc(unsigned pin) {     /* 0-4095 of the supply, -1 without a channel */
    int channel = adc_channel(pin);
    if (channel < 0) return -1;
    mode(pin, 3, 0);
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
}

#ifndef CM_TICKS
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

extern uint32_t _estack, _sidata, _sdata, _edata, _sbss, _ebss;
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

__attribute__((section(".vectors"), used)) static void *const vectors[16] = {
    &_estack, (void *)Reset_Handler, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, 0,
    (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault, (void *)cm_fault,
};
