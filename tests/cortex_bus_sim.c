/* Runs the generated software I2C, SPI, UART and servo code against simulated devices.
   Built by test_cortex_boards.py with bus.c, the shared layer of every board adapter. */
#include <stdint.h>
#include <stddef.h>
#define CM_HZ 16000000u
#define CM_TICKS sim_ticks
uint32_t sim_ticks(void);
void cm_output(unsigned, int); void cm_write(unsigned, int); void cm_input_pullup(unsigned); int cm_read(unsigned);
int cm_i2c(unsigned, unsigned, unsigned, const uint8_t *, size_t, uint8_t *, size_t);
#include "bus.c"
#include "dht.c"

enum { SDA = 1, SCL, TX, RX, SCK, MISO, MOSI, CS, SERVO, DHT };
static int drive[16], slave_low, faults;
static uint32_t now, released;
static int line(unsigned p) { return drive[p] != 0 && !(p == SDA && slave_low); }

/* I2C slave at 0x44: stores what is written, answers 0xA0, 0xA1, ... */
static enum { IDLE, ADDR, WRITE, READ } state;
static int bits, acking, starts, stops, master_ack;
static uint8_t shift, stored[8], next_byte; static unsigned stored_n;
static void i2c_edge(int sda0, int scl0) {
    int sda = line(SDA), scl = line(SCL);
    if (scl0 && scl && sda0 && !sda) { state = ADDR; bits = acking = 0; starts++; return; }
    if (scl0 && scl && !sda0 && sda) { state = IDLE; stops++; return; }
    if (state == IDLE || scl0 == scl) return;
    if (scl) {
        if (state == READ && bits == 8) master_ack = !sda;
        else if (state != READ && !acking) { shift = (uint8_t)(shift << 1 | sda); bits++; }
        return;
    }
    if (state == READ) {
        if (bits == 8 && !acking) { acking = 1; slave_low = 0; return; }
        if (acking) { acking = 0; bits = 0; if (!master_ack) { state = IDLE; return; } shift = next_byte++; }
        slave_low = !(shift >> (7 - bits) & 1); bits++;
        return;
    }
    if (acking) {
        acking = slave_low = 0; bits = 0;
        if (state == ADDR && (shift & 1)) { state = READ; shift = next_byte++; slave_low = !(shift >> 7); bits = 1; }
        else if (state == ADDR) state = WRITE;
        else stored[stored_n++] = shift;
    } else if (bits == 8) {
        if (state == ADDR && shift >> 1 != 0x44) { state = IDLE; return; }
        slave_low = acking = 1;
    }
}

/* SPI mode 0 slave: answers 0x9F, 0x9E, ... */
static uint8_t spi_got[4], spi_in; static unsigned spi_bits;
static uint32_t servo_up, servo_width, seen_period; static unsigned servo_pulses;
static void change(unsigned p, int v) {
    int sda0 = line(SDA), scl0 = line(SCL), before = line(p);
    drive[p] = v;
    if (p == SDA || p == SCL) { if (v == 1) faults++; i2c_edge(sda0, scl0); }
    if (p == SCK && !drive[CS] && !before && v) {
        spi_in = (uint8_t)(spi_in << 1 | line(MOSI));
        if (++spi_bits % 8 == 0) { spi_got[spi_bits/8 - 1] = spi_in; }
    }
    if (p == SERVO && !before && v) { seen_period = now - servo_up; servo_up = now; servo_pulses++; }
    if (p == SERVO && before && !v) servo_width = now - servo_up;
}
void cm_output(unsigned p, int v) { change(p, !!v); }
void cm_write(unsigned p, int v) { change(p, !!v); }
void cm_input_pullup(unsigned p) { change(p, 2); if (p == DHT) released = now; }

/* DHT22: 65.2 %, -10.1 C, starting 30 us after the line is released */
static const uint8_t dht[] = {0x02, 0x8C, 0x80, 0x65, 0x73};
static int dht_level(void) {
    uint32_t us = (now - released)/(CM_HZ/1000000u);
    if (us < 30) return 1;
    if ((us -= 30) < 80) return 0;
    if ((us -= 80) < 80) return 1;
    us -= 80;
    for (unsigned i = 0; i < 40; ++i) {
        uint32_t high = dht[i/8] >> (7 - i%8) & 1 ? 70 : 26;
        if (us < 50) return 0;
        if ((us -= 50) < high) return 1;
        us -= high;
    }
    return us >= 50;
}

/* UART peer at 115200 */
#define BIT (CM_HZ/115200u)
#define PEER_BIT (BIT*103u/100u)   /* a real peer is never exactly on rate */
static const char *peer; static uint32_t peer_start; static char heard[8]; static unsigned heard_n, hb; static uint32_t h0;
int cm_read(unsigned p) {
    if (p == MISO) return (0x9F - spi_bits/8) >> (7 - spi_bits%8) & 1;
    if (p == DHT) return dht_level();
    if (p == RX) {
        if (now < peer_start) return 1;
        uint32_t k = (now - peer_start)/PEER_BIT, n = k/10, b = k%10;
        for (uint32_t i = 0; i <= n; ++i) if (!peer[i]) return 1;
        return b == 0 ? 0 : b == 9 ? 1 : peer[n] >> (b-1) & 1;
    }
    return line(p);
}
uint32_t sim_ticks(void) {
    static uint8_t c;
    now += 7;
    if (!hb && !drive[TX]) { hb = 1; h0 = now; }
    if (hb && now - h0 >= hb*BIT + BIT/2) {
        if (hb == 9) { if (line(TX)) heard[heard_n++] = (char)c; hb = 0; }
        else { c = (uint8_t)(c >> 1 | line(TX) << 7); hb++; }
    }
    return (0u - now) & 0xFFFFFFu;
}

static int host(int op, const void *arg) {
    register int r0 __asm__("r0") = op; register const void *r1 __asm__("r1") = arg;
    __asm__ volatile("bkpt 0xAB" : "+r"(r0) : "r"(r1) : "memory"); return r0;
}
static void check(int good, const char *what) { host(4, good ? "ok " : "FAIL "); host(4, what); host(4, "\n"); }

void Reset_Handler(void) {
    uint8_t out[] = {0x24, 0x5B}, in[3] = {0};
    next_byte = 0xA0;   /* no .data here: this startup copies nothing */
    for (unsigned i = 0; i < 16; ++i) drive[i] = 2;
    check(cm_i2c(SDA, SCL, 0x44, out, 2, in, 3) == 0, "i2c transfer");
    check(stored_n == 2 && stored[0] == 0x24 && stored[1] == 0x5B, "i2c write");
    check(in[0] == 0xA0 && in[1] == 0xA1 && in[2] == 0xA2 && !master_ack, "i2c read");
    check(starts == 2 && stops == 1 && line(SDA) && line(SCL), "i2c repeated start and stop");
    check(cm_i2c(SDA, SCL, 0x45, out, 2, NULL, 0) < 0 && stops == 2, "i2c absent address");
    check(!faults, "i2c lines are never driven high");
    uint8_t tx[] = {0xC5, 0x3A}, rx[2] = {0};
    drive[SCK] = 0;
    check(cm_spi(SCK, MISO, MOSI, CS, tx, rx, 2) == 0 && drive[CS] == 1, "spi transfer");
    check(spi_got[0] == 0xC5 && spi_got[1] == 0x3A, "spi write");
    check(rx[0] == 0x9F && rx[1] == 0x9E, "spi read");
    uint8_t hi[] = {'H', 'i', 0x80};
    drive[TX] = 1;
    check(cm_uart(TX, RX, 115200, hi, 3, 1) == 0, "uart send");
    cm_wait_us(50);
    check(heard_n == 3 && heard[0] == 'H' && heard[1] == 'i' && (uint8_t)heard[2] == 0x80, "uart bytes sent");
    uint8_t got[3] = {0};
    peer = "Uz~"; peer_start = now + 5000;
    check(cm_uart(TX, RX, 115200, got, 3, 0) == 0 && got[0] == 'U' && got[1] == 'z' && got[2] == '~', "uart receive");
    check(cm_uart(TX, RX, 115200, got, 1, 0) < 0, "uart receive times out");
    check(cm_uart(TX, RX, 1000000, hi, 1, 1) < 0, "uart refuses a rate it cannot keep");
    uint32_t t = now; cm_wait_us(1000);
    check(now - t > 15900 && now - t < 16200, "wait_us");
    check(cm_pwm(SERVO, 20000, 1500) == 0 && !servo_pulses, "servo armed");
    t = now; cm_sleep(101);
    check(now - t > 1615000 && now - t < 1617000, "sleep keeps time with a servo");
    check(servo_pulses == 5 && servo_width > 23900 && servo_width < 24200, "servo pulse");
    check(seen_period > 319000 && seen_period < 321000, "servo period");
    cm_pwm(SERVO, 20000, 0); cm_sleep(50);
    check(servo_pulses == 5 && !line(SERVO), "servo stops");
    int celsius = 0; unsigned humidity = 0;
    check(cm_dht22(DHT, &celsius, &humidity) == 0 && celsius == -101 && humidity == 652, "dht22");
    host(0x18, (void *)0x20026);
    for (;;) { }
}
static void fault(void) { check(0, "fault"); host(0x18, (void *)0x20023); for (;;) { } }
extern uint32_t _estack;
__attribute__((section(".vectors"), used)) void *const vectors[16] = {&_estack, Reset_Handler, fault, fault, fault, fault, fault};
