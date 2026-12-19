from machine import Pin, ADC, SoftI2C
from time import sleep_ms

PIN_SCL = 9
PIN_SDA = 8
PIN_SCK = 12
PIN_MISO = 13
PIN_MOSI = 11
PIN_CS = 10
PIN_RX = 16
PIN_TX = 17
PIN_RELAY = 4
PIN_SERVO = 7
PIN_MOTOR_IN1 = 5
PIN_MOTOR_IN2 = 6
RELAY_ACTIVE_LOW = True
def set_relay(on):
    relay.value(bool(on) != RELAY_ACTIVE_LOW)
def set_motor(direction):
    motor_a.off()
    motor_b.off()
    sleep_ms(10)
    if direction == 1:
        motor_a.on()
    elif direction == -1:
        motor_b.on()
from machine import PWM
servo = None
def set_servo(angle):
    global servo
    if not 0 <= angle <= 180:
        raise ValueError('angle')
    pulse = 1000000 + int(angle * 1000000 / 180)
    if servo is None:
        servo = PWM(Pin(PIN_SERVO), freq=50, duty_ns=pulse)
    else:
        servo.duty_ns(pulse)
from machine import SoftSPI
def spi_transfer(data):
    reply = bytearray(len(data))
    cs.off()
    try:
        spi.write_readinto(data, reply)
    finally:
        cs.on()
    return reply
from machine import UART
def uart_send(data):
    return uart.write(data)
from ssd1306 import SSD1306_I2C
def show_text(text):
    if display is not None:
        display.fill(0)
        display.text(text, 0, 0)
        display.show()
SHT31 = 0x45
def sht_word(data):
    crc = 255
    for byte in data[:2]:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ (0x31 if crc & 128 else 0)) & 255
    if crc != data[2]:
        raise ValueError('SHT31 CRC')
    return data[0]*256 + data[1]
BH1750 = 0x23

relay = Pin(PIN_RELAY, Pin.OUT, value=1)
motor_a = Pin(PIN_MOTOR_IN1, Pin.OUT, value=0)
motor_b = Pin(PIN_MOTOR_IN2, Pin.OUT, value=0)
spi = SoftSPI(baudrate=1000000, sck=Pin(PIN_SCK), miso=Pin(PIN_MISO), mosi=Pin(PIN_MOSI))
cs = Pin(PIN_CS, Pin.OUT, value=1)
uart = UART(1, baudrate=9600, rx=Pin(PIN_RX), tx=Pin(PIN_TX))
bus = SoftI2C(sda=Pin(PIN_SDA), scl=Pin(PIN_SCL), freq=100000)
print("I2C", bus.scan())
display = None
try:
    display = SSD1306_I2C(128, 64, bus, addr=0x3d)
    show_text('Ready')
except OSError:
    print('SSD1306 unavailable')
try:
    bus.writeto(BH1750, bytes([0x10]))
    sleep_ms(180)
except OSError:
    print('BH1750 unavailable')
state = False
while True:
    state = not state
    if uart.any():
        print(uart.read())
    try:
        bus.writeto(SHT31, bytes([0x24, 0]))
        sleep_ms(20)
        raw = bus.readfrom(SHT31, 6)
        print('SHT31 C %', -45 + 175*sht_word(raw[:3])/65535, 100*sht_word(raw[3:])/65535)
    except (OSError, ValueError):
        print('SHT31 read failed')
    try:
        light = bus.readfrom(BH1750, 2)
        print('BH1750 lx', (light[0]*256 + light[1])/1.2)
    except OSError:
        print('BH1750 read failed')
    sleep_ms(500)
