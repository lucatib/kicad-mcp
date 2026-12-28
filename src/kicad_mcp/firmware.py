"""Pin aliases from explicit MCU functions. Physical package numbers are never GPIO IDs."""
import re

from . import cortex
from .errors import ToolInputError


def generate(pins, target, overrides, blink_net=None):
    if target not in ("arduino", "esp32", "stm32", "micropython", "zephyr", "cortex_m", "avr", "pic"):
        raise ToolInputError("Choose arduino, esp32, stm32, micropython, cortex_m, zephyr, avr or pic.")
    if overrides.keys() - {p["pin"] for p in pins}:
        raise ToolInputError("Override refers to an unknown pin.")
    lines, skipped, buses, used = [], [], [], set()
    if target == "cortex_m":
        lines.append(cortex.PRELUDE)
    led = None
    for p in pins:
        net = p["net"]
        alias = re.sub("[^A-Z0-9]+", "_", net.upper()).strip("_")
        function = str(overrides.get(p["pin"], p["name"])).upper()
        # KiCad can qualify the function with the package pin, e.g. IO4_8 or P0[23]_9.
        if p["pin"] not in overrides and re.search(r"[\d\]]_", function) and not (
                target == "cortex_m" and cortex.pin(function)):
            function = function.removesuffix("_" + str(p["pin"]).upper())
        if re.search(r"(?:SPI|MOSI|MISO|SCK|SCL|SDA|I2C|UART|USART|(?:^|_)T[X]|(?:^|_)RX)", alias):
            buses.append(p)
        if not alias or net.startswith(("unconnected-", "Net-")):
            skipped.append(p)
            continue
        port = re.fullmatch(r"P([A-K])([0-9]|1[0-5])", function)
        gpio = re.fullmatch(r"(?:GPIO_?|IO)([0-9]+)", function)
        label = (cortex.pin(function) or ("",))[0]
        avr = target == "avr" and not alias[0].isdigit() and re.fullmatch(r"P([A-L])([0-7])", label)
        pic = target == "pic" and not alias[0].isdigit() and re.fullmatch(r"R([A-K])(\d{1,2})|GP(\d)", label)
        if target == "cortex_m" and label and not label.startswith("R"):     # R: a PIC port
            code = cortex.define(alias, function, "GPIO")
        elif avr:
            bank, bit = avr.groups()
            code = (f"#define {alias}_PORT PORT{bank}\n#define {alias}_DDR DDR{bank}\n"
                    f"#define {alias}_INPUT PIN{bank}\n#define {alias}_PIN {bit}")
        elif pic and pic[3]:
            code = (f"#define {alias}_TRIS TRISIObits.TRISIO{pic[3]}\n"
                    f"#define {alias}_PORT GPIObits.GP{pic[3]}")
        elif pic:
            bank, bit = pic[1], pic[2]
            code = (f"#define {alias}_TRIS TRIS{bank}bits.TRIS{bank}{bit}\n"
                    f"#define {alias}_LAT LAT{bank}bits.LAT{bank}{bit}\n"
                    f"#define {alias}_PORT PORT{bank}bits.R{bank}{bit}")
        elif target == "stm32" and port:
            code = (f"#define PIN_{alias}_PORT GPIO{port[1]}\n"
                    f"#define PIN_{alias}_MASK GPIO_PIN_{port[2]}")
        elif target == "zephyr" and port:
            code = f"#define PIN_{alias}_GPIOS <&gpio{port[1].lower()} {port[2]} GPIO_ACTIVE_HIGH>"
        elif target in ("arduino", "esp32", "micropython") and gpio:
            n = int(gpio[1])
            code = f"PIN_{alias} = {n}" if target == "micropython" else f"#define PIN_{alias} {n}"
        else:
            skipped.append(p)
            continue
        if alias in used:
            raise ToolInputError(f"Ambiguous net alias: {alias}.")
        used.add(alias)
        lines.append(code)
        if net == blink_net:
            led = "PIN_" + alias
    if blink_net is not None:
        if not led or target not in ("arduino", "esp32", "micropython"):
            raise ToolInputError("Select a mapped LED net for arduino, esp32 or micropython.")
        if target == "micropython":
            lines.append(f"""
from machine import Pin
from time import sleep_ms

led = Pin({led}, Pin.OUT)
while True:
    led.value(1)
    sleep_ms(500)
    led.value(0)
    sleep_ms(500)""")
        else:
            lines.append(f"""
void setup() {{
    pinMode({led}, OUTPUT);
}}

void loop() {{
    digitalWrite({led}, HIGH);
    delay(500);
    digitalWrite({led}, LOW);
    delay(500);
}}""")
        return {"filename": "main.py" if target == "micropython" else "blink.ino",
                "content": "\n".join(lines)+"\n", "skipped": skipped, "bus_connections": buses,
                "review": "Verify board numbering and LED current limiting before flashing."}
    return {"filename": {"zephyr": "pins.dtsi", "micropython": "pins.py"}.get(target, "pins.h"),
            "content": "\n".join(lines)+"\n", "skipped": skipped, "bus_connections": buses,
            "review": "Check board numbering, alternate functions and active levels before use."}


def extract(source: str) -> dict:
    """Parse literal pin declarations without evaluating firmware."""
    source = re.sub(r"/\*.*?\*/", lambda m: " " + "\n" * m[0].count("\n"), source, flags=re.S)
    assignments, names, halves, skipped = {}, {}, {}, []

    def add(pin, name):
        if assignments.get(pin, name) != name or names.get(name, pin) != pin:
            raise ToolInputError(f"Conflicting assignment for {name} on {pin}.")
        assignments[pin] = name
        names[name] = pin

    found, registers = [], set()
    for number, line in enumerate(source.splitlines(), 1):
        if line.lstrip().startswith("#") or ";" in line:
            line = line.split("//", 1)[0]
        line = line.strip()
        match = re.fullmatch(r"#\s*define\s+(\w+)\s+(.+)", line)
        if not match:
            match = re.fullmatch(
                r"(?:(?:static\s+)?(?:const|constexpr)\s+(?:int|uint8_t|auto|gpio_num_t)\s+)?"
                r"(\w+)\s*=\s*([^;#]+);?\s*(?:#.*)?", line)
        if not match:
            continue
        if cortex.PIC_REGISTER.fullmatch(match[2].strip()):
            registers.add(number)
        found.append((number, match[1].upper(), cortex.notation(match[2].strip())))
    pairs, beside = cortex.port_pairs(found)
    for physical, name in pairs:
        add(physical, name)
    skipped.extend(beside["unknown"])
    for number, key, value in found:
        if number in beside["read"] or number in beside["unknown"]:
            continue
        # A PIC register bit names its signal whatever the macro's suffix: LED_TRIS, LED_LAT, LED.
        if number in registers:
            add(value, re.sub(r"^PIN_|_(?:TRIS|LAT|PORT|PIN|WPU|ANS)$", "", key))
            continue
        # CubeMX main.h uses e.g. LD2_Pin and LD2_GPIO_Port.
        if key.endswith("_GPIO_PORT"):
            name = key[:-10] + "_PORT"
        elif key.endswith("_PIN") and value.startswith("GPIO_PIN_"):
            name = key[:-4] + "_MASK"
        elif key.startswith("PIN_"):
            name = key[4:]
        elif key.endswith("_PIN"):
            name = key[:-4]
        else:
            continue
        half = re.fullmatch(r"(.+)_(PORT|MASK)", name)
        port = re.fullmatch(r"GPIO([A-K])", value)
        mask = re.fullmatch(r"GPIO_PIN_([0-9]|1[0-5])", value)
        dt = re.fullmatch(r"<&gpio([a-k])\s+([0-9]|1[0-5])\s+GPIO_ACTIVE_HIGH>", value)
        gpio = re.fullmatch(r"(?:GPIO_NUM_|GPIO_?|IO)?(0|[1-9][0-9]*)", value)
        if not name:
            skipped.append(number)
        elif half and ((half[2] == "PORT" and port) or (half[2] == "MASK" and mask)):
            pair = halves.setdefault(half[1], {})
            if half[2] in pair:
                raise ToolInputError(f"Duplicate definition for {key}.")
            pair[half[2]] = (port or mask)[1]
        elif dt and name.endswith("_GPIOS"):
            add(f"P{dt[1].upper()}{dt[2]}", name[:-6])
        elif value.startswith("CM_PIN("):
            physical = cortex.literal(value)
            if not physical:
                raise ToolInputError(f"Malformed Cortex-M declaration on line {number}.")
            add(physical, name)
        elif gpio:
            add("GPIO" + gpio[1], name)
        elif cortex.pin(value):
            add(value, name)
        else:
            skipped.append(number)
    for name, pair in halves.items():
        if len(pair) != 2:
            raise ToolInputError(f"Incomplete STM32 PORT/MASK pair for {name}.")
        add("P" + pair["PORT"] + pair["MASK"], name)
    if not assignments:
        raise ToolInputError("No literal pin assignments found. Try #define PIN_LED 4.")
    return {"assignments": assignments, "skipped_lines": sorted(skipped),
            "review": "Numbers mean GPIO IDs. Check board numbering and conditional definitions."}
