# Firmware and external circuits

For STM32Cube HAL C, see the [STM32F401RE GPIO example](../examples/stm32_gpio/README.md).
The ESP32 examples below support a wider set of peripherals.

Use the following MCP calls to generate a new standalone sheet and a diagnostic
program. Pass source text with active declarations only. The parser does not run
a preprocessor or execute the code.

```python
code = """
#define PIN_LED 4
#define PIN_BUTTON 5
#define PIN_POT 6
#define PIN_CLIMATE 7
#define PIN_SDA 8
#define PIN_SCL 9
DHT climate(PIN_CLIMATE, DHT22);
void setup() {
  pinMode(PIN_LED, OUTPUT);
  pinMode(PIN_BUTTON, INPUT_PULLUP);
  Wire.begin(PIN_SDA, PIN_SCL);
}
void loop() {
  int value = analogRead(PIN_POT);
}
"""
sheet = create_firmware_schematic("demo.kicad_sch", "RF_Module:ESP32-S3-MINI-1", code)
program = generate_peripheral_firmware("demo.kicad_sch", "U1", "esp32")
```

Check external, unresolved, skipped_lines and assumptions in the sheet result.
The inferred circuit is a proposal. Names and calls both matter. Use literal
PIN_NAME or NAME_PIN definitions and GPIO numbering. The example uses these
3.3 V conventions.

| Evidence | Proposed circuit | Diagnostic behavior |
| --- | --- | --- |
| LED output | 1k series resistor and LED to ground | Toggle every 500 ms |
| BUTTON or BTN with input pull-up | Normally open switch to ground | Print pressed state |
| POT with analogRead | 10k potentiometer between rails | Print ADC readings |
| DHT constructor with literal DHT22 | Four-pin DHT22 header, supply, data, unused, ground, 10k data pull-up | Print temperature and humidity or read errors every two seconds |
| Wire.begin with SDA and SCL | Header ordered GND, +3V3, SDA, SCL with 4.7k pull-ups | Scan for addresses once at startup |

For existing sheets, the second tool examines netlist connections. It recognizes
the standard KiCad symbols used above, either order of LED and resistor, and
both LED polarities. The DHT22 header must be Connector_Generic:Conn_01x04 with
value DHT22. SDA and SCL must share a peripheral. Review devices and skipped.
The output contains the program text in content. Use the ESP32 Arduino core
with the Adafruit DHT sensor library and its dependencies for DHT22, or select
micropython on an ESP32 with machine and dht modules.

Check pin capabilities, supply, pull-ups, current limiting, sensor pin order
and bus probing compatibility before use. Add board-specific power, boot and
programming circuits separately. The diagnostics do not infer application logic
or device models from a bus alone.

## ESP32 module example

[Open the example](../examples/firmware_modules/modules.kicad_sch), inspect the
[Arduino sketch](../examples/firmware_modules/diagnostics/diagnostics.ino) or
[MicroPython script](../examples/firmware_modules/main.py). Either source can
be passed to create_firmware_schematic with RF_Module:ESP32-S3-MINI-1.

Use Connector_Generic:Conn_01xNN headers with these values and pin orders.
Numbers run from pin 1. UART and SPI signal names are from the MCU perspective.

| Value | Pins in order | Generated behavior |
| --- | --- | --- |
| SPI | GND, +3V3, SCK, MISO, MOSI, CS | Mode 0 at 1 MHz, active-low CS, spiTransfer / spi_transfer |
| UART_9600 | GND, RX, TX | 8N1 with baud from suffix, receive to console, uartSend / uart_send |
| SSD1306_0x3D | GND, +3V3, SDA, SCL | 128×64 OLED, startup message, showText / show_text |
| SHT31_0x45 | Same I2C order | Temperature and humidity |
| BH1750_0x23 | Same I2C order | Illuminance in lux |
| RELAY_LOW or RELAY_HIGH | GND, +5V, relay input | Off at startup, setRelay / set_relay |
| H_BRIDGE | GND, VMOTOR, IN1, IN2 | Stopped at startup, setMotor / set_motor accepts -1, 0, 1 |
| SERVO | GND, +5V, pulse | setServo / set_servo starts pulses on first call, 0–180 degrees |

Use one module per type, one relay polarity, one bus of each kind. Explicit
SPI.begin with four pins and Serial1.begin or Serial2.begin with literal baud,
SERIAL_8N1, RX and TX identify the ports. Regeneration selects UART1.
The recognizer uses a literal OLED or sensor model in source and matches the
supported address literals across that source. Defaults are 0x3C, 0x44 and
0x23 respectively. Alternatives are 0x3D, 0x45 and 0x5C. Check the detected
addresses. Use PIN_MOTOR_IN1 and PIN_MOTOR_IN2 as outputs, PIN_SERVO with attach,
and PIN_RELAY as an output. Set RELAY_ACTIVE_LOW to true for low-trigger modules.
Review the returned module_dependencies before compiling.

The example assumes external +5V and VMOTOR supplies and common ground. Verify
module pin order, input levels, current limits, servo travel, driver stop
behavior and relay polarity before connecting actuators. Supply separate drivers
for the motor and relay. No loads are switched automatically. The connector
models omit the driver internals.

The checked-in schematic adds the following base circuits to the inferred
peripheral connections. Firmware alone cannot reconstruct these circuits.

- J11 accepts a regulated 3.3 V supply on pin 2 with ground on pin 1.
  C1 and C2 provide 10 µF and 100 nF decoupling. Size the supply for both
  the module and its peripherals. J9 supplies the separate 5 V actuator rail
  and J10 supplies VMOTOR. All three inputs use pin 1 for ground.
- R8 (10 kΩ) and C3 (1 µF) delay EN at startup. SW1 pulls EN low to reset.
- R9 pulls GPIO0 high and R10 holds GPIO46 low. Hold SW2 (BOOT), tap SW1
  and release SW2 to enter the serial downloader.
- J12 connects a 3.3 V UART adapter. Connect pin 1 to ground, pin 2 to the
  adapter RX and pin 3 to the adapter TX. This is independent of J5.

See the [Espressif design checklist](https://docs.espressif.com/projects/esp-hardware-design-guidelines/en/latest/esp32s3/schematic-checklist.html).
The example passed KiCad 10 ERC. To repeat the compilation checks from the
repository root, install the listed libraries and run

```sh
arduino-cli compile --fqbn esp32:esp32:esp32s3 examples/firmware_modules/diagnostics
mpy-cross -o main.mpy examples/firmware_modules/main.py
```

The MicroPython board also needs the ssd1306 driver at runtime.
