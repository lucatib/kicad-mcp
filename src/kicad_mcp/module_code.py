"""Diagnostic firmware fragments for validated module headers."""


def emit(devices, names, py, definitions, setup, loop):
    pins = {d["kind"]: names[d["gpio"]] for d in devices}
    info = {d["kind"]: d for d in devices}
    deps, init = [], []
    if "relay" in pins:
        p = pins["relay"]
        low = info["relay"]["module"] == "RELAY_LOW"
        if py:
            definitions.append(f"""RELAY_ACTIVE_LOW = {low}
def set_relay(on):
    relay.value(bool(on) != RELAY_ACTIVE_LOW)""")
            init.append(f"relay = Pin({p}, Pin.OUT, value={int(low)})")
        else:
            definitions.append(f"""#include <driver/gpio.h>
constexpr bool RELAY_ACTIVE_LOW = {str(low).lower()};
void setRelay(bool on) {{ digitalWrite({p}, on != RELAY_ACTIVE_LOW); }}""")
            init.extend([f"gpio_set_level((gpio_num_t){p}, RELAY_ACTIVE_LOW);",
                         f"pinMode({p}, OUTPUT);", "setRelay(false);"])
    if "motor_in1" in pins:
        a, b = pins["motor_in1"], pins["motor_in2"]
        if py:
            init.extend([f"motor_a = Pin({a}, Pin.OUT, value=0)", f"motor_b = Pin({b}, Pin.OUT, value=0)"])
            definitions.append("""def set_motor(direction):
    motor_a.off()
    motor_b.off()
    sleep_ms(10)
    if direction == 1:
        motor_a.on()
    elif direction == -1:
        motor_b.on()""")
        else:
            definitions.append(f"""void setMotor(int direction) {{
  digitalWrite({a}, LOW);
  digitalWrite({b}, LOW);
  delay(10);
  if (direction == 1) digitalWrite({a}, HIGH);
  if (direction == -1) digitalWrite({b}, HIGH);
}}""")
            init.extend([f"pinMode({a}, OUTPUT);", f"pinMode({b}, OUTPUT);", "setMotor(0);"])
    if "servo" in pins:
        p = pins["servo"]
        if py:
            definitions.append(f"""from machine import PWM
servo = None
def set_servo(angle):
    global servo
    if not 0 <= angle <= 180:
        raise ValueError('angle')
    pulse = 1000000 + int(angle * 1000000 / 180)
    if servo is None:
        servo = PWM(Pin({p}), freq=50, duty_ns=pulse)
    else:
        servo.duty_ns(pulse)""")
        else:
            deps.append("ESP32Servo")
            definitions.append(f"""#include <ESP32Servo.h>
Servo servo;
void setServo(int angle) {{
  if (angle < 0 || angle > 180) return;
  if (!servo.attached()) servo.attach({p}, 1000, 2000);
  servo.write(angle);
}}""")
    if "sck" in pins:
        s, i, o, c = [pins[k] for k in ("sck", "miso", "mosi", "cs")]
        if py:
            definitions.append("""from machine import SoftSPI
def spi_transfer(data):
    reply = bytearray(len(data))
    cs.off()
    try:
        spi.write_readinto(data, reply)
    finally:
        cs.on()
    return reply""")
            init.extend([f"spi = SoftSPI(baudrate=1000000, sck=Pin({s}), miso=Pin({i}), mosi=Pin({o}))",
                         f"cs = Pin({c}, Pin.OUT, value=1)"])
        else:
            definitions.append(f"""#include <SPI.h>
void spiTransfer(uint8_t *data, size_t count) {{
  SPI.beginTransaction(SPISettings(1000000, MSBFIRST, SPI_MODE0));
  digitalWrite({c}, LOW);
  for (size_t i = 0; i < count; ++i) data[i] = SPI.transfer(data[i]);
  digitalWrite({c}, HIGH);
  SPI.endTransaction();
}}""")
            init.extend([f"pinMode({c}, OUTPUT);", f"digitalWrite({c}, HIGH);", f"SPI.begin({s}, {i}, {o}, {c});"])
    if "rx" in pins:
        baud = info["rx"]["baud"]
        rx, tx = pins["rx"], pins["tx"]
        if py:
            definitions.append("from machine import UART\ndef uart_send(data):\n    return uart.write(data)")
            init.append(f"uart = UART(1, baudrate={baud}, rx=Pin({rx}), tx=Pin({tx}))")
            loop.extend(["if uart.any():", "    print(uart.read())"])
        else:
            definitions.append("void uartSend(const uint8_t *data, size_t n) { Serial1.write(data, n); }")
            init.append(f"Serial1.begin({baud}, SERIAL_8N1, {rx}, {tx});")
            loop.append("while (Serial1.available()) Serial.write(Serial1.read());")
    setup[:0] = init
    for d in info.get("sda", {}).get("modules", []):
        model = d["model"]
        addr = hex(d["address"])
        if py:
            python_i2c(model, addr, definitions, setup, loop, deps)
        else:
            arduino_i2c(model, addr, definitions, setup, loop, deps)
    return deps


def arduino_i2c(model, addr, definitions, setup, loop, deps):
    if model == "SSD1306":
        deps.extend(["Adafruit SSD1306", "Adafruit GFX"])
        definitions.append("""#include <Adafruit_SSD1306.h>
Adafruit_SSD1306 display(128, 64, &Wire, -1);
bool oledReady;
void showText(const char *text) {
  if (!oledReady) return;
  display.clearDisplay();
  display.setTextColor(SSD1306_WHITE);
  display.setCursor(0, 0);
  display.print(text);
  display.display();
}""")
        setup.extend([f"oledReady = display.begin(SSD1306_SWITCHCAPVCC, {addr}, true, false);",
                      'showText("Ready");'])
    elif model == "SHT31":
        deps.append("Adafruit SHT31")
        definitions.append("#include <Adafruit_SHT31.h>\nAdafruit_SHT31 sht;\nbool shtReady;")
        setup.append(f"shtReady = sht.begin({addr});")
        loop.append('if (shtReady) Serial.printf("SHT31 %.2f C %.2f %%\\n", sht.readTemperature(), sht.readHumidity());')
    elif model == "BH1750":
        deps.append("BH1750 (Christopher Laws)")
        definitions.append("#include <BH1750.h>\nBH1750 lux;\nbool luxReady;")
        setup.append(f"luxReady = lux.begin(BH1750::CONTINUOUS_HIGH_RES_MODE, {addr}, &Wire);")
        loop.append('if (luxReady && lux.measurementReady()) Serial.printf("BH1750 %.2f lx\\n", lux.readLightLevel());')


def python_i2c(model, addr, definitions, setup, loop, deps):
    if model == "SSD1306":
        deps.append("ssd1306")
        definitions.append("""from ssd1306 import SSD1306_I2C
def show_text(text):
    if display is not None:
        display.fill(0)
        display.text(text, 0, 0)
        display.show()""")
        setup.extend(["display = None", "try:", f"    display = SSD1306_I2C(128, 64, bus, addr={addr})",
                      "    show_text('Ready')", "except OSError:", "    print('SSD1306 unavailable')"])
    elif model == "BH1750":
        definitions.append(f"BH1750 = {addr}")
        setup.extend(["try:", "    bus.writeto(BH1750, bytes([0x10]))", "    sleep_ms(180)",
                      "except OSError:", "    print('BH1750 unavailable')"])
        loop.extend(["try:", "    light = bus.readfrom(BH1750, 2)",
                     "    print('BH1750 lx', (light[0]*256 + light[1])/1.2)",
                     "except OSError:", "    print('BH1750 read failed')"])
    elif model == "SHT31":
        definitions.append(f"SHT31 = {addr}")
        definitions.append("""def sht_word(data):
    crc = 255
    for byte in data[:2]:
        crc ^= byte
        for _ in range(8):
            crc = ((crc << 1) ^ (0x31 if crc & 128 else 0)) & 255
    if crc != data[2]:
        raise ValueError('SHT31 CRC')
    return data[0]*256 + data[1]""")
        loop.extend(["try:", "    bus.writeto(SHT31, bytes([0x24, 0]))", "    sleep_ms(20)",
                     "    raw = bus.readfrom(SHT31, 6)",
                     "    print('SHT31 C %', -45 + 175*sht_word(raw[:3])/65535, 100*sht_word(raw[3:])/65535)",
                     "except (OSError, ValueError):", "    print('SHT31 read failed')"])
