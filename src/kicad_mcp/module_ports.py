"""Module connector contracts. Signal order is from the MCU perspective."""
import re

from .errors import ToolInputError

PORTS = {
    "SPI": ("GND", "+3V3", "sck", "miso", "mosi", "cs"),
    "UART": ("GND", "rx", "tx"),
    "RELAY_HIGH": ("GND", "+5V", "relay"),
    "RELAY_LOW": ("GND", "+5V", "relay"),
    "H_BRIDGE": ("GND", "VMOTOR", "motor_in1", "motor_in2"),
    "SERVO": ("GND", "+5V", "servo"),
}
I2C = {"SSD1306": (0x3c, 0x3d), "SHT31": (0x44, 0x45), "BH1750": (0x23, 0x5c)}


def header(name, pins):
    return (f"Connector_Generic:Conn_01x{len(pins):02}", name,
            {str(i): net for i, net in enumerate(pins, 1)})


def displays_and_sensors(code, a, b):
    found = []
    for model, addresses in I2C.items():
        if not re.search(rf"\b(?:Adafruit_)?{model}(?:_I2C)?\b", code, re.I):
            continue
        hits = [n for n in addresses if re.search(rf"\b0x{n:x}\b", code, re.I)]
        if len(hits) > 1:
            raise ToolInputError(f"Ambiguous {model} address.")
        addr = hits[0] if hits else addresses[0]
        found.append(header(f"{model}_0x{addr:02X}", ["GND", "+3V3", a, b]))
    return found or [header("I2C", ["GND", "+3V3", a, b])]


def infer_ports(code, unresolved, parts):
    def token(net):
        return rf"(?:PIN_{net}|{net}_PIN)"

    def add(model, signals, param=""):
        if len(set(signals)) != len(signals) or not set(signals) <= set(unresolved):
            return
        it = iter(signals)
        pins = [next(it) if p.islower() else p for p in PORTS[model]]
        parts.append(header(model + param, pins))
        for net in signals:
            unresolved.remove(net)
            if model in ("H_BRIDGE", "RELAY_HIGH", "SERVO"):
                parts.append(("Device:R", "10k", {"1": net, "2": "GND"}))
            elif model == "RELAY_LOW" or (model == "SPI" and net == signals[-1]):
                parts.append(("Device:R", "10k", {"1": net, "2": "+3V3"}))

    def resolve(name):
        return next((n for n in unresolved if re.fullmatch(token(n), name, re.I)), None)

    normalized = re.sub(r"\s+", "", code)
    spi = re.search(r"SPI\.begin\((\w+),(\w+),(\w+),(\w+)\)", normalized)
    if not spi:
        spi = re.search(r"SoftSPI\(.*?sck=Pin\((\w+)\),miso=Pin\((\w+)\),mosi=Pin\((\w+)\)\)"
                        r"cs=Pin\((\w+),", normalized)
    if spi:
        add("SPI", [resolve(x) for x in spi.groups()])
    uart = re.search(r"Serial[12]\.begin\(([1-9]\d{2,6}),SERIAL_8N1,(\w+),(\w+)\)", normalized)
    if not uart:
        uart = re.search(r"UART\([12],(?:baudrate=)?([1-9]\d{2,6}),rx=Pin\((\w+)\),tx=Pin\((\w+)\)", normalized)
    if uart:
        add("UART", [resolve(uart[2]), resolve(uart[3])], "_" + uart[1])

    def output(net):
        return re.search(rf"(?:pinMode\({token(net)},OUTPUT\)|Pin\({token(net)},Pin.OUT[,)])",
                         normalized, re.I)

    for net in list(unresolved):
        if "RELAY" in net.split("_") and output(net):
            low = "ACTIVE_LOW" in net or re.search(r"\bRELAY_ACTIVE_LOW\s*=?\s*(?:True|true|1)\b", code)
            add("RELAY_LOW" if low else "RELAY_HIGH", [net])
        elif "SERVO" in net.split("_") and re.search(
                rf"(?:\.attach\({token(net)}[,)]|PWM\(Pin\({token(net)}\))", normalized, re.I):
            add("SERVO", [net])
    motor = ["MOTOR_IN1", "MOTOR_IN2"]
    if all(output(n) for n in motor):
        add("H_BRIDGE", motor)
    if any(v in ("SERVO", "RELAY_LOW", "RELAY_HIGH") for _, v, _ in parts):
        parts.append(header("ACTUATOR_SUPPLY", ["GND", "+5V"]))
    if any(v == "H_BRIDGE" for _, v, _ in parts):
        parts.append(header("MOTOR_SUPPLY", ["GND", "VMOTOR"]))


def detect_ports(data, reference, nets, nodes, devices, skipped):
    """Match complete headers only. Reject outputs shared with unrelated components."""
    parts = {c["reference"]: c for c in data["components"]}
    bus = {d["kind"]: d for d in devices if d["kind"] in ("sda", "scl")}
    seen = set()
    for ref, c in parts.items():
        if c["library"] != "Connector_Generic":
            continue
        value = c.get("value", "")
        model = value
        params = {}
        if re.fullmatch(r"UART_[1-9]\d{2,6}", value):
            model, params = "UART", {"baud": int(value[5:])}
        elif value == "UART":
            params["baud"] = 115200
        if model not in PORTS:
            if len(bus) == 2 and c["part"] == "Conn_01x04" and [
                    nets.get((ref, str(i))) for i in range(1, 5)] == [
                        "GND", "+3V3", bus["sda"]["net"], bus["scl"]["net"]]:
                for chip, addresses in I2C.items():
                    for addr in addresses:
                        if value == f"{chip}_0x{addr:02X}" or (value == chip and addr == addresses[0]):
                            if chip in seen:
                                raise ToolInputError(f"Multiple {chip} modules.")
                            seen.add(chip)
                            bus["sda"].setdefault("modules", []).append(
                                dict(model=chip, address=addr, reference=ref))
            continue
        pins = PORTS[model]
        if c["part"] != f"Conn_01x{len(pins):02}":
            continue
        group = []
        for i, role in enumerate(pins, 1):
            net = nets.get((ref, str(i)), "")
            if not role.islower():
                if net.lstrip("/") != role:
                    break
                continue
            peers = [p for p in nodes.get(net, []) if p["reference"] != ref]
            mcu = [p for p in peers if p["reference"] == reference]
            if len(mcu) != 1 or net not in skipped:
                break
            expected = "+3V3" if model == "RELAY_LOW" or role == "cs" else "GND"
            if any(p["reference"] != reference and
                   (parts.get(p["reference"], {}).get("part") != "R" or
                    nets.get((p["reference"], "2" if p["pin"] == "1" else "1")) != expected)
                   for p in peers):
                break
            pin = mcu[0]
            match = re.fullmatch(r"(?:GPIO_?|IO)(\d+)(?:_" + re.escape(pin["pin"]) + ")?",
                                 pin["function"].upper())
            if not match:
                break
            group.append(dict(kind=role, reference=ref, net=net, gpio=int(match[1]), module=model, **params))
        else:
            if any(d["kind"] in seen for d in group) or len({d["net"] for d in group}) != len(group):
                raise ToolInputError(f"Duplicate module signals on {ref}.")
            for d in group:
                seen.add(d["kind"])
                skipped.remove(d["net"])
                devices.append(d)
