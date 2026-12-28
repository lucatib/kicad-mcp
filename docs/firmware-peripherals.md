# Firmware and external circuits

For STM32Cube HAL C, see the [STM32F401RE GPIO example](../examples/stm32_gpio/README.md).
For other Cortex-M microcontrollers, and for buses and sensors on STM32, see [Cortex-M in C](#cortex-m-in-c).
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

## Cortex-M in C

`target="cortex_m"` writes the diagnostics in portable C11 for every module in
the table above, on any Cortex-M symbol whose pins have GPIO names.

```python
program = generate_peripheral_firmware("demo.kicad_sch", "U1", "cortex_m")
program["content"]         # diagnostics.c
program["board"]["files"]  # board.c and board.ld
program["board"]["build"]  # the arm-none-eabi-gcc command
```

Passing `diagnostics.c` to `create_firmware_schematic` draws the same circuit
again. The [example](../examples/cortex_m) is a complete project for a
Nucleo-F401RE: `pio run` in that folder builds it without a framework.

### Reading C written for a vendor SDK

`create_firmware_schematic` reads these pin macros and matches them to the
symbol by port and bit. It infers an LED or a button only from the calls below.
A button needs its pull-up: a pulled-down one stays in `unresolved`. Buses and
sensors are not inferred from vendor calls.

| SDK | Pins | Output | Input with pull-up |
| --- | --- | --- | --- |
| STM32Cube HAL | `LED_Pin` with `LED_GPIO_Port` | `HAL_GPIO_WritePin`, `HAL_GPIO_TogglePin` | `GPIO_PULLUP` |
| Nordic nrfx | `NRF_GPIO_PIN_MAP(0, 13)` | `nrf_gpio_cfg_output` | `nrf_gpio_cfg_input` |
| NXP MCUXpresso | `LED_GPIO GPIOB` with `LED_GPIO_PIN 18U` | `GPIO_PinWrite`, `GPIO_PortToggle` | `GPIO_PinRead` (the pull-up is assumed) |
| NXP LPCOpen | `LED_PORT 1` with `LED_PIN 18` | `Chip_GPIO_SetPinDIROutput` | `Chip_IOCON_PinMux` |
| Microchip ASF4 | `PORT_PA17`, `GPIO(GPIO_PORTA, 17)` | `gpio_set_pin_direction` | `gpio_set_pin_pull_mode` |
| Raspberry Pi Pico | `LED_PIN 25` | `gpio_set_dir` | `gpio_pull_up` |
| Silicon Labs emlib | `LED_PORT gpioPortA` with `LED_PIN 5` | `GPIO_PinModeSet` | `GPIO_PinModeSet` |
| Microchip avr-libc | `LED_PIN PB5`, or `LED_PORT PORTB` with `LED_PIN 5` or `PIN5_bm` | `DDRB \|=` | `DDRD &= ~` and `PORTD \|=` |
| Microchip XC8 | `LED_TRIS TRISBbits.TRISB0`, `LED_PIN RB0` | `LED_TRIS = 0` | `BUTTON_WPU = 1` |
| Microchip MCC | `LED_LAT LATBbits.LATB0` | `LED_SetDigitalOutput`, `LED_SetHigh`, `LED_Toggle` | `BUTTON_SetPullup` |

`generate_firmware_pinout` writes the same pins back for AVR (`target="avr"`:
`PORT`, `DDR`, `PIN` register and bit) and for PIC (`target="pic"`: `TRIS`,
`LAT`, `PORT` bits; a part without `LAT` registers leaves that macro unused).
There is no board adapter or peripheral code for AVR and PIC.

### Board adapters

`board.c` holds the startup code, clock, GPIO, the ADC and software I2C, SPI,
UART and servo pulses. It needs no vendor SDK. None of it has run on real
hardware.

| Family | Clock | Fastest UART | Before flashing |
| --- | --- | --- | --- |
| STM32F0, F1, F3 | 8 MHz | 80000 | On F1 the JTAG pins become GPIO; SWD stays |
| STM32F4, F7, G0, G4, L4 | 16 MHz | 160000 | |
| nRF52 | 64 MHz | 640000 | P0.09 and P0.10 are NFC pins until UICR.NFCPINS frees them |
| LPC17xx | 4 MHz | 40000 | |
| Kinetis KL25Z | 20.97 MHz | 209700 | Keep the words at 0x400 in `board.ld`: others can lock the chip |
| SAMD21 | 8 MHz | 80000 | Linked at address 0, which overwrites an Arduino bootloader |
| RP2040, RP2350 | 12 MHz | 120000 | Needs a 12 MHz crystal |
| EFM32G | 14 MHz | 140000 | |

For other MCUs `board` is null. Implement the `cm_*` functions declared in
`diagnostics.c` with the vendor SDK.

- `cm_adc` returns 0-4095 for 0 V to the supply, or -1 on a pin without a
  channel. Define your own `cm_adc` to replace it; the same holds for `main`.
- The servo is pulsed while `cm_sleep` runs, so one servo is supported and
  the main loop must sleep.
- Memory sizes in `board.ld` fit the smallest part of each family. Raise them.
- Call `cm_ssd1306_init` once before `cm_ssd1306_page`.

#### Analog inputs

| Family | Pins `cm_adc` reads | Worth knowing |
| --- | --- | --- |
| STM32F0, F1, F4, F7, F37x | PA0-7, PB0-1, PC0-5 | |
| STM32F301, F318, F302 up to 64K | PA0-4, PA6, PA7, PB0, PB1, PB11, PB13, PC0-3 | |
| STM32F303 up to 64K, F328, F334 | PA0-7, PB0-2, PB12-15, PC0-5 | ADC1 and ADC2 |
| STM32F302 and F303 of 128K and more, F358, F398 | PA0-7, PB2, PB11 (384K and more), PC0-5 | ADC3 and ADC4 are not used |
| STM32G0 | PA0-7, PB0-2, PB10-12, PC4, PC5; PB7 on the small packages | |
| STM32G4 | PA0-7, PB0-2, PB11, PB12, PB14, PB15, PC0-5 | ADC1 and ADC2 |
| STM32L4 | PA0-7, PB0, PB1, PC0-5 | |
| nRF52 | P0.02-05, P0.28-31 | |
| LPC17xx | P0.2, P0.3, P0.23-26, P1.30, P1.31 | |
| Kinetis KL25Z | PTB0-3, PTC0-2, PTD1, PTD5, PTD6, PTE20-23, PTE29, PTE30 | Not calibrated |
| SAMD21 | PA02-11, PB00-09 | |
| RP2040, RP2350A | GPIO26-29 | ADC clocked at 12 MHz, not the 48 MHz of the data sheet |
| RP2350B | GPIO40-47 | As above |
| EFM32G | PD0-7 | |

A package may not bring out every pin of its family.

The tests build a complete image for each family with GCC ARM and check the
data its boot ROM reads. On Linux they also run every `cm_adc` against plain
memory standing in for the registers, which checks the channel each pin selects
but not the converter. In QEMU they run the STM32L4 and nRF52 GPIO code on
emulated chips, and the buses, DHT22 and servo against simulated devices. Set
`ARM_GCC` and `QEMU_ARM` to the two programs if they are not on PATH; without
them these tests are skipped.
