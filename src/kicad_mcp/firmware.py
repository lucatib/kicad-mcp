"""Pin aliases from explicit MCU functions. Physical package numbers are never GPIO IDs."""
import re

from .errors import ToolInputError


def generate(pins, target, overrides):
    if target not in ("arduino", "esp32", "stm32", "micropython", "zephyr"):
        raise ToolInputError("Choose arduino, esp32, stm32, micropython or zephyr.")
    if overrides.keys() - {p["pin"] for p in pins}:
        raise ToolInputError("Override refers to an unknown pin.")
    lines, skipped, buses, used = [], [], [], set()
    for p in pins:
        net = p["net"]
        alias = re.sub("[^A-Z0-9]+", "_", net.upper()).strip("_")
        function = str(overrides.get(p["pin"], p["name"])).upper()
        if re.search(r"(?:SPI|MOSI|MISO|SCK|SCL|SDA|I2C|UART|USART|(?:^|_)T[X]|(?:^|_)RX)", alias):
            buses.append(p)
        if not alias or net.startswith(("unconnected-", "Net-")):
            skipped.append(p)
            continue
        port = re.fullmatch(r"P([A-K])([0-9]|1[0-5])", function)
        gpio = re.fullmatch(r"(?:GPIO_?|IO)([0-9]+)", function)
        if target == "stm32" and port:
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
    return {"filename": {"zephyr": "pins.dtsi", "micropython": "pins.py"}.get(target, "pins.h"),
            "content": "\n".join(lines)+"\n", "skipped": skipped, "bus_connections": buses,
            "review": "Check board numbering, alternate functions and active levels before use."}
