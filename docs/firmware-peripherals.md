# Firmware and external circuits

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
