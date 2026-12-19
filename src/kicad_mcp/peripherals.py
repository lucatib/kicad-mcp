"""Infer a small set of external circuits and recognize them by netlist topology."""
import re

from . import cortex, firmware, module_ports, module_code
from .errors import ToolInputError


def infer(code):
    result = firmware.extract(code)
    parts = []
    unresolved = []
    if re.search(r"(?m)^[ \t]*#define PIN_\w+\s+CM_PIN\(", code):
        clean = re.sub(r"/\*.*?\*/|//[^\n]*", " ", code, flags=re.S)
        if set(result["assignments"].values()) & {"GND", "VCC", "VDD", "VSS", "VIN", "VBUS", "VEE", "VAA", "VMOTOR"}:
            raise ToolInputError("Refusing supply-like signal.")
        return cortex.infer(clean.replace("\r\n", "\n"), result)
    code = re.sub(r"""/\*.*?\*/|//[^\n]*|"[^"\n]*"|'[^'\n]*'""", ' ', code, flags=re.S)
    code = re.sub(r"(?m)#(?!define\b).*$", "", code)
    code = re.sub(r'(?m)^\s*#(?!define\b).*$', '', code)
    bus = {}
    for gpio, net in result["assignments"].items():
        if net in ("GND", "VCC", "VDD", "VSS", "VIN", "VBUS", "VEE", "VAA", "VMOTOR"):
            raise ToolInputError(f"Refusing supply-like signal {net}.")
        key = rf"(?:PIN_{net}|{net}_PIN)"
        tags = set(net.split("_"))
        mode = re.findall(rf"\b(?:pinMode|Pin)\s*\(\s*{key}\s*,\s*([^)]*)\)", code, re.I)
        modes = {re.sub(r"\s|Pin\.", "", m) for m in mode}
        if re.fullmatch(r"P[A-K]\d+", gpio):
            port_pin = rf"(?:{net}_GPIO_Port\s*,\s*{net}_Pin|PIN_{net}_PORT\s*,\s*PIN_{net}_MASK)\b"
            if re.search(rf"\bHAL_GPIO_(?:Toggle|Write)Pin\s*\(\s*{port_pin}", code, re.I):
                modes.add("OUTPUT")
                if re.fullmatch(r"(?:LD|LED)\d+", net):
                    tags.add("LED")
            if re.search(rf"\bHAL_GPIO_ReadPin\s*\(\s*{port_pin}", code, re.I):
                modes.add("INPUT_PULLUP")
                if re.fullmatch(r"(?:B|BTN|BUTTON)\d+", net):
                    tags.add("BUTTON")
        vendor = cortex.vendor_mode(code, net)
        if vendor and not modes:
            modes.add(vendor)
            # SDK boards number theirs: LED0, SW1
            tags |= {re.sub(r"\d+$", "", t) for t in tags}
        if not modes and re.search(
                rf"\bDHT\s+\w+\s*\(\s*{key}\s*,\s*DHT22\s*\)|"
                rf"\bdht\.DHT22\(Pin\({key}\)\)", code, re.I):
            parts.extend([("Connector_Generic:Conn_01x04", "DHT22",
                           {"1": "+3V3", "2": net, "4": "GND"}),
                          ("Device:R", "10k", {"1": net, "2": "+3V3"})])
        elif tags & {"LED", "LEDS"} and modes in ({"OUTPUT"}, {"OUT"}, {"OUT,value=0"}):
            link = "ANODE_" + net
            if link in result["assignments"].values():
                raise ToolInputError(f"Internal LED net {link} already in use.")
            parts.extend([("Device:R", "1k", {"1": net, "2": link}),
                          ("Device:LED", "LED", {"2": link, "1": "GND"})])
        elif tags & {"BTN", "BUTTON", "SW"} and modes in ({"INPUT_PULLUP"}, {"IN,PULL_UP"}):
            parts.append(("Switch:SW_Push", "SW_Push", {"1": net, "2": "GND"}))
        elif tags & {"POT", "POTENTIOMETER"} and not modes and re.search(
                rf"\banalogRead\s*\(\s*{key}\s*\)|\bADC\(Pin\({key}\)\)", code, re.I):
            parts.append(("Device:R_Potentiometer", "10k", {"1": "+3V3", "2": net, "3": "GND"}))
        elif not modes and tags & {"SDA", "SCL"}:
            bus[net] = key
        else:
            unresolved.append(net)
    if bus:
        pairs = [(a, b) for a in bus for b in bus if a != b and "SDA" in a.split("_")
                 and "SCL" in b.split("_") and re.search(
                     rf"\bWire\.begin\s*\(\s*{bus[a]}\s*,\s*{bus[b]}\s*\)|"
                     rf"\bSoftI2C\(sda=Pin\({bus[a]}\),\s*scl=Pin\({bus[b]}\)", code, re.I)]
        if len(pairs) == 1:
            a, b = pairs[0]
            parts.extend(module_ports.displays_and_sensors(code, a, b))
            for name in (a, b):
                parts.append(("Device:R", "4.7k", {"1": name, "2": "+3V3"}))
                del bus[name]
        unresolved.extend(bus)
    module_ports.infer_ports(code, unresolved, parts)
    result.update(parts=parts, unresolved=unresolved,
                  assumptions="3.3 V, active-high LEDs (1k), grounded buttons, 10k pots, "
                              "DHT22 header with 10k pull-up, I2C header with 4.7k pull-ups. "
                              "External +5V and VMOTOR supplies, 3.3V-compatible drivers, active-high "
                              "relay unless specified. Verify polarity, addresses and connector order.")
    return result


def detect(data, reference, *, stm32=False):
    parts = {c["reference"]: c["library"] + ":" + c["part"] for c in data["components"]}
    sensors = {c["reference"] for c in data["components"] if c.get("value") == "DHT22"
               and parts[c["reference"]] == "Connector_Generic:Conn_01x04"}
    if reference not in parts:
        raise ToolInputError(f"Unknown MCU reference {reference}.")
    nets = {}
    nodes = {}
    for net in data["nets"]:
        nodes[net["name"]] = net["nodes"]
        for p in net["nodes"]:
            nets[p["reference"], p["pin"]] = net["name"]

    def rail(name):
        return {"GND": 0, "+3V3": 1}.get(name)

    def series(name, previous):
        others = [p for p in nodes.get(name, []) if p["reference"] != previous]
        if len(others) != 1:
            return None, None, None
        p = others[0]
        ref, pin = p["reference"], p["pin"]
        return parts.get(ref), ref, pin

    def other(ref, pin):
        return nets.get((ref, "2" if pin == "1" else "1"))

    devices, skipped = [], []
    for (ref, pin), name in nets.items():
        if ref != reference or rail(name) is not None or name.startswith("unconnected-"):
            continue
        node = next(p for p in nodes[name] if p["reference"] == ref and p["pin"] == pin)
        function = node["function"].upper()
        match = re.fullmatch(r"(?:GPIO_?|IO)(\d+)(?:_" + re.escape(pin) + ")?", function)
        if stm32:
            match = re.fullmatch(r"(P[A-K](?:[0-9]|1[0-5]))(?:_" + re.escape(pin) + ")?", function)
        if not match:
            skipped.append(name)
            continue
        item = dict(gpio=match[1] if stm32 else int(match[1]), net=name)
        peers = [p for p in nodes[name] if p["reference"] != ref]
        sensor = [p["reference"] for p in peers if p["reference"] in sensors and p["pin"] == "2"]
        if sensor:
            if (len(sensor) == 1 and len(peers) == 2 and
                    rail(nets.get((sensor[0], "1"))) == 1 and rail(nets.get((sensor[0], "4"))) == 0
                    and any(parts.get(p["reference"]) == "Device:R" and
                            rail(other(p["reference"], p["pin"])) == 1 for p in peers)):
                devices.append(dict(item, kind="dht22", reference=sensor[0]))
            else:
                skipped.append(name)
            continue
        kind, peer, leg = series(name, ref)
        if kind == "Switch:SW_Push" and rail(other(peer, leg)) == 0:
            devices.append(dict(item, kind="button", reference=peer))
            continue
        if kind == "Device:R_Potentiometer" and leg == "2" and {
                rail(nets.get((peer, i))) for i in ("1", "3")} == {0, 1}:
            devices.append(dict(item, kind="pot", reference=peer))
            continue
        if kind in ("Device:R", "Device:LED"):
            mid = other(peer, leg)
            if mid and rail(mid) is None and len(nodes[mid]) == 2:
                end, last, side = series(mid, peer)
                if {kind, end} == {"Device:R", "Device:LED"}:
                    led, polarity = (peer, leg) if kind == "Device:LED" else (last, side)
                    if (polarity, rail(other(last, side))) in {("2", 0), ("1", 1)}:
                        devices.append(dict(item, kind="led", reference=led, active_high=polarity == "2"))
                        continue
        role = name.split("/")[-1].upper().split("_")[-1]
        if role in ("SDA", "SCL") and len(nodes[name]) > 1:
            devices.append(dict(item, kind=role.lower()))
            continue
        skipped.append(name)
    def endpoints(name):
        return {p["reference"] for p in nodes[name] if p["reference"] != reference
                and parts.get(p["reference"]) != "Device:R"}

    buses = [d for d in devices if d["kind"] in ("sda", "scl")]
    if (len(buses) != 2 or buses[0]["kind"] == buses[1]["kind"]
            or not endpoints(buses[0]["net"]) & endpoints(buses[1]["net"])):
        skipped.extend(d["net"] for d in devices if d["kind"] in ("sda", "scl"))
        devices = [d for d in devices if d["kind"] not in ("sda", "scl")]
    if not stm32:
        module_ports.detect_ports(data, reference, nets, nodes, devices, skipped)
    if len({d["gpio"] for d in devices}) != len(devices):
        raise ToolInputError("Multiple functions on the same GPIO.")
    return devices, skipped


def generate(data, reference, target):
    if target == "cortex_m":
        return cortex.generate(data, reference)
    if target == "stm32":
        from .stm32 import diagnostics
        devices, skipped = detect(data, reference, stm32=True)
        return diagnostics(data, reference, devices, skipped)
    devices, skipped = detect(data, reference)
    if not devices:
        raise ToolInputError("No supported peripheral topology on GPIO pins.")
    if target not in ("esp32", "micropython"):
        raise ToolInputError("Choose esp32, micropython, stm32 or cortex_m.")
    py = target == "micropython"
    names = {}
    definitions, setup, loop, sensors = [], [], [], []
    for d in devices:
        kind, gpio = d["kind"], d["gpio"]
        alias = "PIN_" + re.sub("[^A-Z0-9]+", "_", d["net"].upper()).strip("_")
        if alias in names.values() or alias == "PIN_":
            raise ToolInputError(f"Ambiguous GPIO alias {alias}.")
        names[gpio] = alias
        definitions.append(f"{alias} = {gpio}" if py else f"#define {alias} {gpio}")
        var = f"gpio{gpio}"
        if kind == "dht22":
            if py:
                setup.append(f"{var} = dht.DHT22(Pin({alias}))")
                sensors.extend(["try:", f"    {var}.measure()",
                                f'    print("{alias} C %", {var}.temperature(), {var}.humidity())',
                                "except OSError:", f'    print("{alias} read failed")'])
            else:
                definitions.append(f"DHT {var}({alias}, DHT22);")
                setup.append(f"{var}.begin();")
                sensors.extend([f"float t{gpio} = {var}.readTemperature();",
                                f"float h{gpio} = {var}.readHumidity();",
                                f'if (isnan(t{gpio}) || isnan(h{gpio})) Serial.println("{alias} read failed");',
                                f'else Serial.printf("{alias} %.1f C %.1f %%\\n", t{gpio}, h{gpio});'])
        elif kind == "led":
            on = int(d["active_high"])
            if py:
                setup.append(f"{var} = Pin({alias}, Pin.OUT, value={1-on})")
                loop.append(f"{var}.value({on} if state else {1-on})")
            else:
                setup.extend([f"pinMode({alias}, OUTPUT);", f"digitalWrite({alias}, {1-on});"])
                loop.append(f"digitalWrite({alias}, state ? {on} : {1-on});")
        elif kind in ("button", "pot"):
            button = kind == "button"
            if py:
                setup.append(f"{var} = Pin({alias}, Pin.IN, Pin.PULL_UP)" if button
                             else f"{var} = ADC(Pin({alias}))")
                read = f"not {var}.value()" if button else f"{var}.read_u16()"
                loop.append(f'print("{alias}", {read})')
            else:
                if button:
                    setup.append(f"pinMode({alias}, INPUT_PULLUP);")
                read = f"digitalRead({alias}) == LOW" if button else f"analogRead({alias})"
                loop.extend([f'Serial.print("{alias} ");', f"Serial.println({read});"])
    bus = {d["kind"]: names[d["gpio"]] for d in devices}
    if "sda" in bus:
        a, b = bus["sda"], bus["scl"]
        if py:
            setup.extend([f"bus = SoftI2C(sda=Pin({a}), scl=Pin({b}), freq=100000)",
                          'print("I2C", bus.scan())'])
        else:
            setup.extend([f"if (Wire.begin({a}, {b})) {{",
                          "  for (int addr = 8; addr < 120; ++addr) {",
                          "    Wire.beginTransmission(addr);",
                          '    if (Wire.endTransmission() == 0) Serial.println(addr, HEX);',
                          "  }", "}", 'else Serial.println("I2C init failed");'])
    dependencies = module_code.emit(devices, names, py, definitions, setup, loop)
    if py:
        if sensors:
            definitions.insert(0, "import dht")
            setup.append("ticks = 0")
            loop.extend(["ticks = (ticks + 1) % 4", "if ticks == 0:",
                         *["    " + line for line in sensors]])
        lines = ["from machine import Pin, ADC, SoftI2C", "from time import sleep_ms", "",
                 *definitions, "", *setup, "state = False", "while True:", "    state = not state",
                 *["    " + line for line in loop], "    sleep_ms(500)"]
    else:
        if sensors:
            definitions.insert(0, "#include <DHT.h>")
            loop.extend(["static unsigned long last = 0;", "if (millis() - last >= 2000UL) {",
                         "  last = millis();", *["  " + line for line in sensors], "}"])
        lines = ["#include <Arduino.h>", "#include <Wire.h>", "", *definitions, "",
                 "void setup() {", "  Serial.begin(115200);", *["  " + line for line in setup],
                 "}", "", "void loop() {", "  static bool state = false;", "  state = !state;",
                 *["  " + line for line in loop], "  delay(500);", "}"]
    return dict(filename="main.py" if py else "diagnostics.ino", content="\n".join(lines)+"\n",
                devices=devices, skipped=skipped, module_dependencies=dependencies,
                review="Verify GPIO output, pull-up and ADC capabilities and I2C probing before use.")
