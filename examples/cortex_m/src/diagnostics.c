/* C11. Link the board adapter for the chosen MCU and verify pin mux. */
#include <stdint.h>
#include <stddef.h>
#define CM_PIN(label,bank,bit,role) ((bank)*32u+(bit))

#define PIN_BUTTON CM_PIN("PC13", 2, 13, BUTTON)
volatile int pressed_BUTTON;
#define PIN_DHT22 CM_PIN("PB5", 1, 5, DHT22)
#define PIN_LED CM_PIN("PA5", 0, 5, LED)
#define PIN_POT CM_PIN("PA0", 0, 0, POT)
volatile int adc_POT;
#define PIN_SCL CM_PIN("PB8", 1, 8, SCL)
#define PIN_SDA CM_PIN("PB9", 1, 9, SDA)
#define PIN_SCK CM_PIN("PB13", 1, 13, SCK)
#define PIN_MISO CM_PIN("PB14", 1, 14, MISO)
#define PIN_MOSI CM_PIN("PB15", 1, 15, MOSI)
#define PIN_CS CM_PIN("PB12", 1, 12, CS)
#define PIN_RX CM_PIN("PA3", 0, 3, RX)
#define PIN_TX CM_PIN("PA2", 0, 2, TX)
#define CM_UART_BAUD 9600
#define PIN_RELAY_LOW CM_PIN("PC7", 2, 7, RELAY_LOW)
#define PIN_MOTOR_IN1 CM_PIN("PA8", 0, 8, MOTOR_IN1)
#define PIN_MOTOR_IN2 CM_PIN("PA10", 0, 10, MOTOR_IN2)
#define PIN_SERVO CM_PIN("PB6", 1, 6, SERVO)
#define CM_SSD1306_ADDR 0x3C
#define CM_SHT31_ADDR 0x44
#define CM_BH1750_ADDR 0x23

/* Board contract. Bus functions return zero on success, negative on failure. */
void cm_output(unsigned pin, int initial);
void cm_write(unsigned pin, int value);
void cm_input_pullup(unsigned pin);
int cm_read(unsigned pin);
int cm_adc(unsigned pin);
int cm_i2c(unsigned sda, unsigned scl, unsigned address,
           const uint8_t *tx, size_t nt, uint8_t *rx, size_t nr);
int cm_spi(unsigned sck, unsigned miso, unsigned mosi, unsigned cs,
           const uint8_t *tx, uint8_t *rx, size_t count);
int cm_uart(unsigned tx, unsigned rx, unsigned baud, uint8_t *data, size_t length, int send);
int cm_pwm(unsigned pin, unsigned period_us, unsigned pulse_us);
void cm_wait_us(unsigned us);
void cm_sleep(unsigned ms);


static int cm_level(unsigned pin, int level) {
    for (unsigned i = 0; i < 100; ++i) {
        if (cm_read(pin) == level) return 0;
        cm_wait_us(1);
    }
    return -1;
}

int cm_dht22(unsigned pin, int *temperature_x10, unsigned *humidity_x10) {
    uint8_t bytes[5] = {0};
    cm_output(pin, 0);
    cm_sleep(2);
    cm_input_pullup(pin);
    if (cm_level(pin, 0) || cm_level(pin, 1) || cm_level(pin, 0)) return -1;
    for (unsigned i = 0; i < 40; ++i) {
        if (cm_level(pin, 1)) return -1;
        cm_wait_us(38);
        int bit = cm_read(pin);
        if (bit < 0 || cm_level(pin, 0)) return -1;
        bytes[i/8] = (uint8_t)((bytes[i/8] << 1) | bit);
    }
    if ((uint8_t)(bytes[0]+bytes[1]+bytes[2]+bytes[3]) != bytes[4]) return -2;
    *humidity_x10 = (bytes[0] << 8) | bytes[1];
    *temperature_x10 = ((bytes[2] & 127) << 8) | bytes[3];
    if (bytes[2] & 128) *temperature_x10 = -*temperature_x10;
    return 0;
}

int read_DHT22(int *t, unsigned *h) { return cm_dht22(PIN_DHT22, t, h); }
void set_relay(int on) { cm_write(PIN_RELAY_LOW, (!!on) ^ 1); }
int set_servo_us(unsigned us) {
    if (us < 1000 || us > 2000) return -1;
    return cm_pwm(PIN_SERVO, 20000, us);
}
void set_motor(int direction) {
    cm_write(PIN_MOTOR_IN1, 0);
    cm_write(PIN_MOTOR_IN2, 0);
    cm_sleep(10);
    if (direction == 1) cm_write(PIN_MOTOR_IN1, 1);
    if (direction == -1) cm_write(PIN_MOTOR_IN2, 1);
}
int serial_io(uint8_t *data, size_t length, int send) {
    return cm_uart(PIN_TX, PIN_RX, CM_UART_BAUD, data, length, send);
}
int spi_transfer(const uint8_t *tx, uint8_t *rx, size_t n) {
    return cm_spi(PIN_SCK, PIN_MISO, PIN_MOSI, PIN_CS, tx, rx, n);
}
int cm_bus(unsigned addr, const uint8_t *tx, size_t n, uint8_t *rx, size_t m) {
    return cm_i2c(PIN_SDA, PIN_SCL, addr, tx, n, rx, m);
}

/* 128x64 panel with its own charge pump. Call once, then send the eight pages. */
int cm_ssd1306_init(void) {
    static const uint8_t cmd[] = {0, 0xAE, 0xD5,0x80, 0xA8,0x3F, 0xD3,0, 0x40, 0x8D,0x14, 0x20,2, 0xA1, 0xC8,
                                  0xDA,0x12, 0x81,0xCF, 0xD9,0xF1, 0xDB,0x40, 0xA4, 0xA6, 0xAF};
    return cm_bus(CM_SSD1306_ADDR, cmd, sizeof cmd, NULL, 0);
}

int cm_ssd1306_page(unsigned page, const uint8_t pixels[128]) {
    if (page > 7) return -1;
    uint8_t cmd[] = {0,0x20,2,(uint8_t)(0xb0+page),0,0x10};
    uint8_t data[129] = {0x40};
    for (unsigned i=0; i<128; ++i) data[1+i] = pixels[i];
    if (cm_bus(CM_SSD1306_ADDR,cmd,sizeof cmd,NULL,0)) return -1;
    return cm_bus(CM_SSD1306_ADDR,data,sizeof data,NULL,0);
}


static int cm_crc_ok(const uint8_t *p) {
    uint8_t c = 255;
    for (int i = 0; i < 2; ++i) {
        c ^= p[i];
        for (int b = 0; b < 8; ++b) c = (uint8_t)((c << 1) ^ ((c & 128) ? 49 : 0));
    }
    return c == p[2];
}
int cm_sht31(int *temperature_x100, unsigned *humidity_x100) {
    const uint8_t cmd[] = {0x24,0};
    uint8_t data[6];
    if (cm_bus(CM_SHT31_ADDR, cmd, 2, NULL, 0)) return -1;
    cm_sleep(20);
    if (cm_bus(CM_SHT31_ADDR, NULL, 0, data, 6)) return -1;
    if (!cm_crc_ok(data) || !cm_crc_ok(data+3)) return -2;
    *temperature_x100 = ((data[0]*256+data[1])*17500/65535)-4500;
    *humidity_x100 = (data[3]*256+data[4])*10000/65535;
    return 0;
}


int cm_bh1750(unsigned *lux) {
    uint8_t cmd = 0x20, data[2];
    if (cm_bus(CM_BH1750_ADDR, &cmd, 1, NULL, 0)) return -1;
    cm_sleep(185);
    if (cm_bus(CM_BH1750_ADDR, NULL, 0, data, 2)) return -1;
    *lux = (data[0]*256u+data[1])*5u/6u;
    return 0;
}

void diagnostics_init(void) {
    cm_input_pullup(PIN_BUTTON);
    cm_output(PIN_LED, 0);
    cm_output(PIN_RELAY_LOW, 1);
    cm_output(PIN_MOTOR_IN1, 0);
    cm_output(PIN_MOTOR_IN2, 0);
}

void diagnostics_tick(void) {
    static int state;
    state ^= 1;
    pressed_BUTTON = cm_read(PIN_BUTTON) == 0;
    cm_write(PIN_LED, state ^ 0);
    adc_POT = cm_adc(PIN_POT);
}
