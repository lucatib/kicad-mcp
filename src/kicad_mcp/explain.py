"""What a schematic does, read from its netlist: supplies, functional blocks and buses.

`explain` walks the netlist of `circuit.Circuit` and recognises the common
building blocks by how their parts are wired, not only by their names:
regulators with their feedback dividers, crystals and load capacitors, LEDs
and their resistors, transistor switches and what drives them, dividers, RC
filters, pull-ups, current shunts, protection parts, decoupling, connectors
and the ICs with their supplies and buses. Values it can compute (divider
ratio, filter cut-off, LED current, regulator feedback gain) come with each
block. Every recognition is an inference from names, values and wiring.
"""

from __future__ import annotations

import math
import re
from collections import defaultdict

from .circuit import Circuit, Part, is_power, natural_key, parse_value

_GROUND = re.compile(r"^(?:[ADPSC]?GND\w*|GND\w*|VSS\w*|VEE|0V|EARTH|PE)$", re.I)
_VOLTS = re.compile(r"(?:^|[^\w.])?([+-])?(\d+)V(\d+)|([+-])?(\d+(?:\.\d+)?)V(?![A-Z])", re.I)

_MCU = re.compile(r"MICROCONTROLLER|\bMCU\b|STM32|ESP32|ESP8266|ATMEGA|ATTINY|ATSAM|SAMD\d|RP2040|RP2350|"
                  r"\bPIC1\d|\bPIC3\d|DSPIC|NRF5\d|EFM32|EFR32|GD32|\bCH32|MSP430|\bLPC\d|CORTEX-M|RA\dM|\bNUC\d|"
                  r"\bN76E|\bHT32|\bMKL\d|\bMK\d\d|\bR5F|\bAT32", re.I)
_REG = re.compile(r"REGULATOR|\bLDO\b|BUCK|BOOST|STEP.?DOWN|STEP.?UP|DC.?DC|CONVERTER|\b78[LM]?\d\d|\b79[LM]?\d\d|1117|"
                  r"LM317|LM2596|MP1584|MP2307|TPS5\d|TPS6\d|XL\d{4}|\bAP2112|\bMCP1700|\bLM1117", re.I)
_IFACE = re.compile(r"TRANSCEIVER|\bPHY\b|RS.?485|RS.?232|\bCAN\b|\bLIN\b|USB.*(?:UART|BRIDGE|SERIAL)|"
                    r"ISOLATOR|LEVEL.?SHIFT|ETHERNET|TJA1\d{3}|SIT10\d\d|MCP25[56]\d|SN65HVD|\bMAX3\d\d\b|MAX485|"
                    r"\bCH340|\bCP210\d|\bFT232", re.I)
_KINDS = [  # IC kinds after microcontroller, regulator and interface
    (re.compile(r"SENSOR|ACCELEROMETER|GYRO|MAGNETOMETER|TEMPERATURE|HUMIDITY|PRESSURE", re.I), "sensor"),
    (re.compile(r"CURRENT.?SENSE|AMPLIFIER|OP.?AMP|OPAMP|COMPARATOR|INSTRUMENTATION|\b\w*4558|LM358|LM324|"
                r"\bTL0[78]\d|NE5532|\bOPA\d|MCP60\d|\bINA\d", re.I), "amplifier"),
    (re.compile(r"EEPROM|FLASH|SRAM|FRAM|MEMORY", re.I), "memory"),
    (re.compile(r"\bADC\b|ANALOG.TO.DIGITAL|\bDAC\b|DIGITAL.TO.ANALOG", re.I), "converter"),
    (re.compile(r"DRIVER|H.?BRIDGE|GATE DRIVE|MOTOR", re.I), "driver"),
    (re.compile(r"CHARGER|BATTERY MANAGEMENT|\bBMS\b|FUEL GAUGE", re.I), "battery management"),
    (re.compile(r"\bRTC\b|REAL.TIME CLOCK", re.I), "real-time clock"),
    (re.compile(r"LOGIC|GATE|BUFFER|FLIP.?FLOP|MULTIPLEXER|\bMUX\b|SHIFT REGISTER|74(?:HC|LVC|AHC|ACT)", re.I),
     "logic"),
]
_BUSES = [  # (bus, pattern on a net's last name or a pin name); CAN before UART: CAN_TX
    ("CAN", re.compile(r"CAN", re.I)),
    ("USB", re.compile(r"USB|^D[+-]$|^DP$|^DM$|^D_?[PN]$", re.I)),
    ("I2C", re.compile(r"SDA|SCL|I2C|IIC", re.I)),
    ("SPI", re.compile(r"MOSI|MISO|SCLK|\bSCK\b|SPI|COPI|CIPO", re.I)),
    ("UART", re.compile(r"UART|USART|\bTXD?\b|\bRXD?\b|_TXD?$|_RXD?$|^TXD?_|^RXD?_", re.I)),
    ("RS-485", re.compile(r"RS.?485", re.I)),
    ("SWD", re.compile(r"SWDIO|SWCLK|\bSWO\b", re.I)),
    ("JTAG", re.compile(r"\bTDI\b|\bTDO\b|\bTMS\b|\bTCK\b|JTAG", re.I)),
    ("Ethernet", re.compile(r"RMII|MDIO|\bMDC\b|ETH", re.I)),
]
_ORDER = ["regulator", "protection", "connector", "microcontroller", "interface", "sensor", "amplifier",
          "converter", "memory", "driver", "battery management", "real-time clock", "logic",
          "integrated circuit", "valve", "transformer", "crystal", "current sense", "switch", "led", "divider", "filter", "pull-up",
          "pull-down", "series resistor", "decoupling", "capacitor", "inductor", "rectifier",
          "potentiometer", "relay", "transducer", "battery", "diode", "button", "test point", "part"]


def _last(net: str) -> str:
    return net.rstrip("/").rsplit("/", 1)[-1]


def volts(net: str) -> float | None:
    """The voltage in a supply's name: "+3V3" 3.3, "+5V" 5, "VDD_1V8" 1.8, "-12V" -12; None for "VCC"."""
    m = _VOLTS.search(_last(net))
    if not m:
        return None
    if m.group(2):
        sign, value = m.group(1), float(f"{m.group(2)}.{m.group(3)}")
    else:
        sign, value = m.group(4), float(m.group(5))
    return -value if sign == "-" else value


def _si(value: float, unit: str) -> str:
    for scale, prefix in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n"),
                          (1e-12, "p")):
        if abs(value) >= scale:
            return f"{value / scale:.3g} {prefix}{unit}"
    return f"{value:.3g} {unit}"


def _prefix(ref: str) -> str:
    return ref.rstrip("0123456789?").upper()


class _Reader:
    def __init__(self, c: Circuit):
        self.c = c
        self.used: set[str] = set()
        self.blocks: list[dict] = []
        self.source: dict[str, list[str]] = defaultdict(list)
        self.switch_nodes: set[str] = set()  # a converter's SW node is no supply, though its pin is power_out

    # --- what nets and parts are ---------------------------------------------------
    def ground(self, net: str) -> bool:
        return bool(_GROUND.match(_last(net)))

    def rail(self, net: str) -> bool:
        if not net or self.ground(net) or net in self.switch_nodes:
            return False
        n = self.c.nets.get(net)
        return bool(n and is_power(n)) or volts(net) is not None and _last(net)[:1] in "+-V"

    def signal(self, net: str) -> bool:
        return bool(net) and not self.ground(net) and not self.rail(net)

    def text(self, p: Part) -> str:
        return f"{p.lib_id} {p.value} {p.description} {p.keywords}"

    def pins(self, ref: str) -> dict[str, str]:
        return self.c.pin_nets.get(ref, {})

    def pin_name(self, ref: str, pin: str) -> str:
        net = self.pins(ref).get(pin)
        if net:
            for nd in self.c.nets[net].nodes:
                if nd.reference == ref and nd.pin == pin and nd.function:
                    return nd.function
        p = self.c.parts.get(ref)
        return p.pins.get(pin, ("", ""))[0] if p else ""

    def pin_type(self, ref: str, pin: str) -> str:
        net = self.pins(ref).get(pin)
        if net:
            for nd in self.c.nets[net].nodes:
                if nd.reference == ref and nd.pin == pin and nd.type:
                    return nd.type
        p = self.c.parts.get(ref)
        return p.pins.get(pin, ("", ""))[1] if p else ""

    def named(self, ref: str) -> dict[str, str]:
        """Pin name (upper case, '~' and numbers dropped) -> net."""
        out = {}
        for pin, net in self.pins(ref).items():
            name = self.pin_name(ref, pin).upper()
            if name and name != "~" and name != pin:
                out.setdefault(name, net)
        return out

    def two(self, ref: str) -> tuple[str, str] | None:
        nets = list(self.pins(ref).values())
        return (nets[0], nets[1]) if len(nets) == 2 else None

    def other(self, ref: str, net: str) -> str | None:
        pair = self.two(ref)
        if not pair or net not in pair:
            return None
        return pair[1] if pair[0] == net else pair[0]

    def on(self, net: str) -> list[str]:
        n = self.c.nets.get(net)
        return sorted({nd.reference for nd in n.nodes}, key=natural_key) if n else []

    def kind_of(self, ref: str) -> str:
        p = self.c.parts[ref]
        pre, text = _prefix(ref), self.text(p).upper()
        if pre in ("R", "RN") or p.lib_id.endswith((":R", ":R_Small", ":R_US")):
            return "resistor"
        if pre in ("C", "CP") or p.lib_id.split(":")[-1].startswith(("C_", "CP")) or p.lib_id.endswith(":C"):
            return "capacitor"
        if pre in ("FB",) or "FERRITE" in text:
            return "ferrite"
        if pre in ("L",):
            return "inductor"
        if pre in ("F", "FU") or "FUSE" in text:
            return "fuse"
        if pre in ("Y", "X", "XTAL") and ("CRYSTAL" in text or "RESONATOR" in text or "OSC" in text or pre == "Y"):
            return "crystal"
        if pre in ("D", "LED") and "LED" in text:
            return "led"
        if pre in ("D", "TVS") and re.search(r"TVS|ESD|SMBJ|SMAJ|SMCJ|PESD|TPD\d|USBLC|P6KE|1\.5KE|ZENER", text):
            return "tvs"
        if pre == "D":
            return "rectifier" if "BRIDGE" in text else "diode"
        if pre == "Q" or re.search(r"MOSFET|TRANSISTOR|\bBJT\b|\bNPN\b|\bPNP\b", text):
            return "transistor"
        if pre in ("J", "P", "CN", "CON") or "CONNECTOR" in text or "CONN_" in text:
            return "connector"
        if pre in ("TP",):
            return "test point"
        if pre in ("RV", "VR", "POT") or "POTENTIOMETER" in text:
            return "potentiometer"
        if "TRANSFORMER" in text:
            return "transformer"
        if pre in ("V",) and re.search(r"TRIODE|PENTODE|TETRODE|VALVE|\bTUBE\b|RECTIFIER", text):
            return "valve"
        if pre in ("K", "RL", "RLY") or "RELAY" in text:
            return "relay"
        if pre in ("LS", "SP", "BZ") or re.search(r"SPEAKER|BUZZER", text):
            return "transducer"
        if pre in ("BT", "BAT") or "BATTERY" in text and pre != "U":
            return "battery"

        if pre in ("SW", "S", "BTN"):
            return "switch"
        if len(self.pins(ref)) > 2 or pre in ("U", "IC", "PS", "M", "A"):
            return "ic"
        return "other"

    def ic_kind(self, ref: str) -> str:
        text = self.text(self.c.parts[ref])
        named = self.named(ref)
        if _MCU.search(text):
            return "microcontroller"
        if _REG.search(text) or ({"VIN", "VI", "IN"} & set(named) and {"VOUT", "VO", "OUT", "SW", "LX"} & set(named)
                                 and not _IFACE.search(text)):
            return "regulator"
        if _IFACE.search(text):
            return "interface"
        for pattern, kind in _KINDS:
            if pattern.search(text):
                return kind
        return "integrated circuit"

    def ics(self, net: str, skip=()) -> list[str]:
        return [r for r in self.on(net) if r not in skip and r in self.c.parts and self.kind_of(r) == "ic"]

    def where(self, ref: str, net: str) -> str:
        """'U2 (PA5)': a part and its pin name on `net`."""
        for pin, n in self.pins(ref).items():
            if n == net:
                name = self.pin_name(ref, pin)
                return f"{ref} ({name})" if name and name != "~" and name != pin else f"{ref} pin {pin}"
        return ref

    def label(self, ref: str) -> str:
        p = self.c.parts.get(ref)
        return f"{ref} ({p.value})" if p and p.value else ref

    def add(self, kind: str, parts: list[str], nets, text: str, values: dict | None = None, use=True) -> dict:
        block = {"kind": kind, "parts": list(dict.fromkeys(parts)),
                 "nets": sorted({n for n in nets if n}, key=natural_key), "text": text}
        if values:
            block["values"] = values
        self.blocks.append(block)
        if use:
            self.used.update(block["parts"])
        return block

    def free(self, kind: str) -> list[str]:
        return [r for r in sorted(self.c.parts, key=natural_key) if r not in self.used and self.kind_of(r) == kind]

    def ohms(self, ref: str) -> float | None:
        return parse_value(self.c.parts[ref].value)

    # --- recognisers ---------------------------------------------------------------
    def regulators(self):
        for ref in sorted(self.c.parts, key=natural_key):
            if self.kind_of(ref) != "ic" or self.ic_kind(ref) != "regulator":
                continue
            named = self.named(ref)
            pick = lambda *names: next((named[n] for n in names if n in named), None)  # noqa: E731
            vin = pick("VIN", "VI", "IN", "PVIN", "VCC", "VDD")
            vout = pick("VOUT", "VO", "OUT", "OUTPUT", "VOUT1")
            parts, notes, values = [ref], [], {}
            sw = pick("SW", "LX", "PH")
            if sw:
                self.switch_nodes.add(sw)
            if not vout and sw:
                for l_ref in self.on(sw):
                    if self.kind_of(l_ref) == "inductor":
                        vout = self.other(l_ref, sw)
                        parts.append(l_ref)
                        notes.append(f"inductor {self.label(l_ref)}")
                        break
            if not vout:
                vout = next((n for p, n in self.pins(ref).items()
                             if self.pin_type(ref, p) == "power_out" and not self.ground(n) and n != sw), None)
            if not vin:
                vin = next((n for p, n in self.pins(ref).items()
                            if self.pin_type(ref, p) == "power_in" and self.rail(n) and n != vout), None)
            fb = pick("FB", "ADJ", "VFB", "ADJ/GND")
            if fb and not self.ground(fb):
                top = bottom = None
                for r in self.on(fb):
                    if self.kind_of(r) != "resistor":
                        continue
                    far = self.other(r, fb)
                    if far and self.ground(far):
                        bottom = r
                    elif far:
                        top = r
                if top and bottom and self.ohms(top) and self.ohms(bottom):
                    gain = 1 + self.ohms(top) / self.ohms(bottom)
                    values["feedback_gain"] = gain
                    parts += [top, bottom]
                    line = f"feedback divider {top}/{bottom} sets Vout = Vref × {gain:.3g}"
                    if vout and volts(vout):
                        line += f" (Vref ≈ {volts(vout) / gain:.3g} V for {volts(vout):g} V)"
                    notes.append(line)
            kind = "switching" if sw else "linear"
            values.update({k: v for k, v in (("input", vin), ("output", vout)) if v})
            values["type"] = kind
            text = f"{self.label(ref)} is a {kind} regulator"
            if vin or vout:
                text += f": {vin or '?'} → {vout or '?'}"
            if notes:
                text += "; " + "; ".join(notes)
            self.add("regulator", parts, [vin, vout, fb, sw], text + ".", values)
            if vout:
                self.source[vout].append(ref)

    def crystals(self):
        for ref in self.free("crystal"):
            nets = [n for n in self.pins(ref).values() if not self.ground(n)]
            caps, ics = [], []
            for n in nets:
                for r in self.on(n):
                    kind = self.kind_of(r)
                    if kind == "capacitor" and (o := self.other(r, n)) and self.ground(o):
                        caps.append(r)
                    elif kind == "ic" and r not in ics:
                        ics.append(r)
            values = {"frequency": self.c.parts[ref].value}
            text = f"{self.label(ref)} is a crystal"
            if ics:
                values["clocks"] = ics[0]
                names = [self.where(ics[0], n).split(" ", 1)[-1].strip("()") for n in nets if ics[0] in self.on(n)]
                text += f" clocking {ics[0]} ({', '.join(names)})"
            if caps:
                values["load_caps"] = caps
                text += f", with load capacitors {', '.join(self.label(c) for c in caps)}"
            self.add("crystal", [ref, *caps], nets, text + ".", values)

    def shunts(self):
        for ref in self.free("resistor"):
            ohms, pair = self.ohms(ref), self.two(ref)
            if not pair or ohms is None or not 0 < ohms < 1:
                continue
            a, b = pair
            readers = [u for u in self.ics(a) if u in self.ics(b) or self.ground(b)]
            readers = [u for u in readers if u in self.on(a) and u in self.on(b)] or readers
            if not readers:
                continue
            u = readers[0]
            self.add("current sense", [ref, u], [a, b],
                     f"{self.label(ref)} is a {_si(ohms, 'Ω')} current shunt between {a} and {b}, "
                     f"read by {self.label(u)}.", {"ohms": ohms, "read_by": u}, use=False)
            self.used.add(ref)

    def leds(self):
        for ref in self.free("led"):
            pair = self.two(ref)
            if not pair:
                self.add("led", [ref], [], f"{self.label(ref)} is an LED.")
                continue
            resistor, drive, ret = None, None, None
            for i, n in enumerate(pair):
                rs = [r for r in self.on(n) if r != ref and self.kind_of(r) == "resistor"]
                if len(self.on(n)) == 2 and rs:
                    resistor, drive, ret = rs[0], self.other(rs[0], n), pair[1 - i]
                    break
            if not resistor:
                drive, ret = pair
            parts = [ref] + ([resistor] if resistor else [])
            values = {}
            if self.rail(drive) or self.rail(ret):
                rail = drive if self.rail(drive) else ret
                text = f"{self.label(ref)} is a power indicator on {rail}"
            else:
                drivers = self.ics(drive) or self.ics(ret)
                if drivers:
                    net = drive if drivers[0] in self.on(drive) else ret
                    values["driven_by"] = drivers[0]
                    text = f"{self.label(ref)} is a status LED driven by {self.where(drivers[0], net)}"
                else:
                    text = f"{self.label(ref)} is an LED between {drive} and {ret}"
            if resistor:
                text += f" through {self.label(resistor)}"
                v, r = volts(drive) if self.rail(drive) else None, self.ohms(resistor)
                if v and r and self.ground(ret):
                    current = (abs(v) - 2.0) / r
                    if current > 0:
                        values["current_a"] = current
                        text += f", about {_si(current, 'A')} (taking 2 V across the LED)"
            self.add("led", parts, pair + (drive,) if drive else pair, text + ".", values)

    def switches(self):
        for ref in self.free("transistor"):
            named = self.named(ref)
            gate = next((named[n] for n in ("G", "GATE", "B", "BASE") if n in named), None)
            drain = next((named[n] for n in ("D", "DRAIN", "C", "COLLECTOR") if n in named), None)
            source = next((named[n] for n in ("S", "SOURCE", "E", "EMITTER") if n in named), None)
            if not gate:
                self.add("switch", [ref], self.pins(ref).values(), f"{self.label(ref)} is a transistor.")
                continue
            parts, drive_net = [ref], gate
            for r in self.on(gate):
                if r == ref or self.kind_of(r) != "resistor":
                    continue
                far = self.other(r, gate)
                if far and (self.ground(far) or far == source):
                    parts.append(r)  # gate pull-down
                elif far and self.signal(far) and drive_net == gate:
                    parts.append(r)
                    drive_net = far
            drivers = self.ics(drive_net)
            values = {}
            if drain:
                values["switches"] = drain
            text = f"{self.label(ref)} switches {drain or '?'}"
            if source:
                text += f" to {source}"
            if drivers:
                values["driven_by"] = drivers[0]
                text += f", driven by {self.where(drivers[0], drive_net)}"
                if drive_net != gate:
                    text += f" through {self.label(parts[1])}"
            elif drive_net:
                text += f", control on {drive_net}"
            extra = [p for p in parts[1:] if self.other(p, gate) in (source,) or
                     (self.other(p, gate) and self.ground(self.other(p, gate)))]
            if extra:
                text += f"; {', '.join(extra)} hold{'s' if len(extra) == 1 else ''} it off"
            self.add("switch", parts, [gate, drain, source, drive_net], text + ".", values)

    def protection(self):
        for ref in self.free("tvs"):
            pair = self.two(ref)
            nets = list(self.pins(ref).values())
            zener = re.search(r"ZENER|BZX|BZT|1N47\d\d|1N53\d\d|MMSZ", self.text(self.c.parts[ref]), re.I)
            if pair and (self.ground(pair[0]) or self.ground(pair[1])):
                guarded = pair[1] if self.ground(pair[0]) else pair[0]
                text = f"{self.label(ref)} clamps {guarded} to {pair[0] if self.ground(pair[0]) else pair[1]}"
            else:
                text = f"{self.label(ref)} clamps {' to '.join(nets)}"
            text += " (a Zener: it holds that voltage)" if zener else " against surges and ESD"
            self.add("protection", [ref], nets, text + ".")
        for ref in self.free("fuse"):
            pair = self.two(ref)
            text = f"{self.label(ref)} fuses {pair[0]} → {pair[1]}" if pair else f"{self.label(ref)} is a fuse"
            self.add("protection", [ref], pair or [], text + ".")
        for ref in self.free("diode"):
            pair = self.two(ref)
            if pair and self.rail(pair[0]) and self.rail(pair[1]):
                self.add("protection", [ref], pair, f"{self.label(ref)} sits in series between {pair[0]} and "
                         f"{pair[1]}: reverse-polarity protection or supply OR-ing.")
        for ref in self.free("rectifier"):
            nets = sorted(set(self.pins(ref).values()), key=natural_key)
            self.add("rectifier", [ref], nets, f"{self.label(ref)} is a bridge rectifier on {', '.join(nets)}.")

    def dividers(self):
        resistors = self.free("resistor")
        for top in resistors:
            for mid in self.pins(top).values():
                if top in self.used or not self.signal(mid):
                    continue
                t_net = self.other(top, mid)
                if not t_net or self.ground(t_net):
                    continue
                for bottom in [r for r in self.on(mid) if r != top and r in resistors and r not in self.used]:
                    b_net = self.other(bottom, mid)
                    if not b_net or not self.ground(b_net):
                        continue
                    rt, rb = self.ohms(top), self.ohms(bottom)
                    if not rt or not rb:
                        continue
                    ratio = rb / (rt + rb)
                    if ratio > 0.95:  # a grid stopper or series resistor above a leak resistor
                        continue
                    values = {"ratio": ratio, "from": t_net, "to": mid}
                    text = f"{top}/{bottom} ({self.c.parts[top].value}/{self.c.parts[bottom].value}) scale {t_net} by {ratio:.3g}"
                    if volts(t_net) is not None:
                        values["volts"] = volts(t_net) * ratio
                        text += f" to {values['volts']:.3g} V"
                    text += f" on {mid}"
                    readers = self.ics(mid)
                    if readers:
                        values["read_by"] = readers[0]
                        text += f", read by {self.where(readers[0], mid)}"
                    caps = [c for c in self.on(mid) if self.kind_of(c) == "capacitor" and c not in self.used
                            and self.other(c, mid) and self.ground(self.other(c, mid))]
                    if caps:
                        text += f", filtered by {', '.join(self.label(c) for c in caps)}"
                    self.add("divider", [top, bottom, *caps], [t_net, mid], text + ".", values)
                    break

    def filters(self):
        for r in self.free("resistor"):
            pair = self.two(r)
            if not pair:
                continue
            for i, out in enumerate(pair):
                inp = pair[1 - i]
                if not self.signal(out) or self.rail(inp):
                    continue
                caps = [c for c in self.on(out) if self.kind_of(c) == "capacitor" and c not in self.used
                        and (o := self.other(c, out)) and self.ground(o)]
                ohms = self.ohms(r)
                farads = parse_value(self.c.parts[caps[0]].value) if caps else None
                if not caps or not ohms or not farads:
                    continue
                fc = 1 / (2 * math.pi * ohms * farads)
                what = "smooth" if fc < 10 else "low-pass"
                text = (f"{self.label(r)} and {self.label(caps[0])} {what} {inp} into {out} "
                        f"(cut-off about {_si(fc, 'Hz')}" + (", a supply filter stage)" if fc < 10 else ")"))
                readers = [u for u in self.ics(out)]
                values = {"cutoff_hz": fc, "from": inp, "to": out}
                if readers:
                    values["read_by"] = readers[0]
                    text += f", read by {self.where(readers[0], out)}"
                self.add("filter", [r, caps[0]], [inp, out], text + ".", values)
                break

    def pulls(self):
        for r in self.free("resistor"):
            pair = self.two(r)
            if not pair:
                continue
            for i, fixed in enumerate(pair):
                net = pair[1 - i]
                if not self.signal(net) or not (self.rail(fixed) or self.ground(fixed)):
                    continue
                up = self.rail(fixed)
                ohms = self.ohms(r)
                if not up and ohms is not None and 0 < ohms <= 10:
                    self.add("current sense", [r], [net, fixed],
                             f"{self.label(r)} is a low-value resistor from {net} to {fixed}: current sensing, "
                             f"or a cathode/emitter/source resistor.", {"ohms": ohms, "net": net})
                    break
                kind = "pull-up" if up else "pull-down"
                text = f"{self.label(r)} pulls {net} {'up to' if up else 'down to'} {fixed}"
                ends = [x for x in self.on(net) if x != r and self.kind_of(x) in ("ic", "connector", "transistor")]
                if ends:
                    text += f" ({', '.join(self.where(x, net) for x in ends[:4])})"
                self.add(kind, [r], [net, fixed], text + ".", {"net": net, "to": fixed})
                break

    def series(self):
        for r in self.free("resistor"):
            pair = self.two(r)
            if not pair:
                continue
            ohms = self.ohms(r)
            if any(map(self.ground, pair)) and (self.rail(pair[0]) or self.rail(pair[1])):
                rail = pair[0] if self.rail(pair[0]) else pair[1]
                self.add("series resistor", [r], pair, f"{self.label(r)} ties {rail} to ground: a bleeder, load "
                         f"or reference resistor.")
                continue
            what = "a 0 Ω link" if ohms == 0 else "in series"
            self.add("series resistor", [r], pair, f"{self.label(r)} is {what} between {pair[0]} and {pair[1]}.")

    def decoupling(self):
        by_rail = defaultdict(list)
        for cap in self.free("capacitor"):
            pair = self.two(cap)
            if pair and self.ground(pair[1]) and self.rail(pair[0]):
                by_rail[pair[0]].append(cap)
            elif pair and self.ground(pair[0]) and self.rail(pair[1]):
                by_rail[pair[1]].append(cap)
        for rail, caps in sorted(by_rail.items(), key=lambda kv: natural_key(kv[0])):
            loads = self.loads(rail)
            text = f"{', '.join(self.label(c) for c in caps)} decouple{'s' if len(caps) == 1 else ''} {rail}"
            if loads:
                text += f" for {', '.join(loads[:8])}"
            self.add("decoupling", caps, [rail], text + ".", {"rail": rail, "loads": loads})
        for cap in self.free("capacitor"):
            pair = self.two(cap)
            if not pair:
                continue
            farads = parse_value(self.c.parts[cap].value)
            if any(map(self.ground, pair)):
                net = pair[1] if self.ground(pair[0]) else pair[0]
                what = "a bulk (reservoir) capacitor on" if farads and farads >= 10e-6 else "a capacitor from"
                text = f"{self.label(cap)} is {what} {net} to ground"
            elif self.signal(pair[0]) and self.signal(pair[1]):
                text = f"{self.label(cap)} couples {pair[0]} and {pair[1]} (AC coupling or compensation)"
            else:
                text = f"{self.label(cap)} sits between {pair[0]} and {pair[1]}"
            self.add("capacitor", [cap], pair, text + ".")
        for ref in self.free("inductor") + self.free("ferrite"):
            pair = self.two(ref)
            if pair:
                what = "ferrite bead" if self.kind_of(ref) == "ferrite" else "inductor"
                article = "a" if what.startswith("f") else "an"
                self.add("inductor", [ref], pair, f"{self.label(ref)} is {article} {what} from {pair[0]} to {pair[1]}.")

    def loads(self, rail: str) -> list[str]:
        out = []
        for nd in self.c.nets[rail].nodes:
            ref = nd.reference
            if ref in out or ref in self.source.get(rail, []) or ref not in self.c.parts:
                continue
            if self.kind_of(ref) == "ic" and (nd.type or self.pin_type(ref, nd.pin)) in ("power_in", ""):
                out.append(ref)
        return sorted(out, key=natural_key)

    def ic_blocks(self, buses: dict[str, list[str]]):
        for ref in sorted(self.c.parts, key=natural_key):
            if ref in self.used or self.kind_of(ref) != "ic":
                continue
            kind = self.ic_kind(ref)
            p = self.c.parts[ref]
            supplies = sorted({n for pin, n in self.pins(ref).items()
                               if self.rail(n) and self.pin_type(ref, pin) in ("power_in", "")}, key=natural_key)
            on_buses = sorted(b for b, devices in buses.items() if ref in devices)
            values = {}
            text = f"{self.label(ref)} is " + ("a microcontroller" if kind == "microcontroller"
                                                else f"an {kind}" if kind[0] in "aeiou" else f"a {kind}")
            if p.description and p.description.lower() not in text.lower():
                text += f" ({p.description})"
            if supplies:
                values["supplies"] = supplies
                text += f", supplied from {', '.join(supplies)}"
            if on_buses:
                values["buses"] = on_buses
                text += f"; on {', '.join(on_buses)}"
            if kind == "interface":
                bus = next((b for b, pat in _BUSES if pat.search(self.text(p)) or
                            any(pat.search(n) for n in self.named(ref))), None)
                if bus:
                    values["bus"] = bus
            signals = [f"{self.pin_name(ref, pin) or pin} → {n}" for pin, n in
                       sorted(self.pins(ref).items(), key=lambda kv: natural_key(kv[0])) if self.signal(n)]
            if signals:
                values["signals"] = signals
            self.add(kind, [ref], self.pins(ref).values(), text + ".", values)

    def connectors(self):
        for ref in self.free("connector"):
            nets = sorted(set(self.pins(ref).values()), key=natural_key)
            powers = [n for n in nets if self.rail(n) or self.ground(n)]
            text = f"{self.label(ref)} is a connector carrying {', '.join(nets) if nets else 'no nets'}"
            self.add("connector", [ref], nets, text + ".", {"power": powers} if powers else None)
        for ref in self.free("test point"):
            nets = list(self.pins(ref).values())
            self.add("test point", [ref], nets, f"{ref} is a test point on {', '.join(nets) or 'nothing'}.")
        for ref in self.free("switch"):
            nets = list(self.pins(ref).values())
            self.add("button", [ref], nets, f"{self.label(ref)} is a switch on {', '.join(nets)}.")
        words = {"potentiometer": "a potentiometer", "transformer": "a transformer", "valve": "a valve (tube)",
                 "relay": "a relay", "transducer": "a speaker or buzzer", "battery": "a battery",
                 "diode": "a diode", "inductor": "an inductor", "ferrite": "a ferrite bead", "other": "a part"}
        for kind, word in words.items():
            for ref in self.free(kind):
                p = self.c.parts[ref]
                nets = sorted(set(self.pins(ref).values()), key=natural_key)
                text = f"{self.label(ref)} is {word}"
                if p.description and p.description.lower() not in text.lower():
                    text += f" ({p.description})"
                if kind == "valve":
                    supplies = sorted({n for n in nets if self.rail(n)}, key=natural_key)
                    if supplies:
                        text += f", heater/supply on {', '.join(supplies)}"
                elif kind == "diode" and len(nets) == 2:
                    text += f" between {nets[0]} and {nets[1]}"
                elif nets:
                    text += f" on {', '.join(nets[:8])}" + (" ..." if len(nets) > 8 else "")
                self.add(kind if kind != "other" else "part", [ref], nets, text + ".")

    def bus_map(self) -> dict[str, dict]:
        found: dict[str, dict] = {}
        for name, net in self.c.nets.items():
            if self.ground(name) or self.rail(name):
                continue
            labels = [_last(name)] + [self.pin_name(nd.reference, nd.pin) for nd in net.nodes
                                      if self.kind_of(nd.reference) == "ic" if nd.reference in self.c.parts]
            for bus, pat in _BUSES:
                if any(pat.search(lab or "") for lab in labels):
                    row = found.setdefault(bus, {"kind": bus, "nets": [], "devices": [], "connectors": []})
                    row["nets"].append(name)
                    for nd in net.nodes:
                        if nd.reference not in self.c.parts:
                            continue
                        k = self.kind_of(nd.reference)
                        key = "devices" if k == "ic" else "connectors" if k == "connector" else None
                        if key and nd.reference not in row[key]:
                            row[key].append(nd.reference)
                    break
        for row in found.values():
            row["nets"].sort(key=natural_key)
            row["devices"].sort(key=natural_key)
            row["connectors"].sort(key=natural_key)
        return found

    def rails(self) -> list[dict]:
        out = []
        for name, net in sorted(self.c.nets.items(), key=lambda kv: natural_key(kv[0])):
            if not self.rail(name):
                continue
            sources = list(self.source.get(name, []))
            if not sources:
                sources = sorted({nd.reference for nd in net.nodes if nd.type == "power_out"
                                  and nd.reference in self.c.parts}, key=natural_key)
            if not sources:
                for nd in net.nodes:
                    ref = nd.reference
                    if ref not in self.c.parts:
                        continue
                    kind = self.kind_of(ref)
                    if kind in ("connector", "transformer", "rectifier", "battery"):
                        sources.append(ref)
                    elif kind in ("fuse", "ferrite", "inductor", "diode") and (far := self.other(ref, name)):
                        sources += [r for r in self.on(far) if r in self.c.parts and self.kind_of(r) == "connector"]
                        if self.rail(far) and far != name:
                            sources.append(far)
            decoupling = [c for c in self.on(name) if c in self.c.parts and self.kind_of(c) == "capacitor"
                          and (o := self.other(c, name)) and self.ground(o)]
            row = {"net": name, "volts": volts(name), "sources": sorted(set(sources), key=natural_key),
                   "loads": self.loads(name), "decoupling": decoupling}
            out.append(row)
        return out


def explain(c: Circuit) -> dict:
    r = _Reader(c)
    r.regulators()
    r.protection()
    r.crystals()
    r.shunts()
    r.leds()
    r.switches()
    r.dividers()
    r.filters()
    r.pulls()
    r.series()
    r.decoupling()
    buses = r.bus_map()
    r.ic_blocks({b: row["devices"] for b, row in buses.items()})
    r.connectors()
    rails = r.rails()

    for row in buses.values():
        pulls = [b["parts"][0] for b in r.blocks if b["kind"] == "pull-up" and b["values"]["net"] in row["nets"]]
        if pulls:
            row["pull_ups"] = pulls
        bits = [f"{row['kind']} bus on {', '.join(row['nets'])}"]
        if row["devices"]:
            bits.append("between " + ", ".join(r.label(d) for d in row["devices"]))
        if row["connectors"]:
            bits.append("out through " + ", ".join(row["connectors"]))
        if pulls:
            bits.append("pull-ups " + ", ".join(pulls))
        row["text"] = "; ".join(bits) + "."

    rank = {k: i for i, k in enumerate(_ORDER)}
    blocks = sorted(r.blocks, key=lambda b: (rank.get(b["kind"], len(rank)), natural_key(b["parts"][0])))
    explanation = []
    for rail in rails:
        line = f"{rail['net']}" + (f" ({rail['volts']:g} V)" if rail["volts"] is not None else "")
        only_conn = rail["sources"] and all(s in c.parts and r.kind_of(s) == "connector" for s in rail["sources"])
        if only_conn:
            line += f" enters or leaves through {', '.join(rail['sources'])}"
        elif rail["sources"]:
            line += f" comes from {', '.join(rail['sources'])}"
        else:
            line += " has no source found"
        if rail["loads"]:
            line += f" and feeds {', '.join(rail['loads'])}"
        explanation.append(line + ".")
    explanation += [b["text"] for b in blocks]
    explanation += [row["text"] for row in buses.values()]
    covered = {p for b in blocks for p in b["parts"]}
    unexplained = sorted((ref for ref in c.parts if ref not in covered), key=natural_key)
    loose = [ref for ref in unexplained if not c.pin_nets.get(ref)]
    if loose:
        explanation.append(f"{', '.join(loose)} {'has' if len(loose) == 1 else 'have'} no pin connected.")
    return {
        "source": c.source,
        "summary": {"parts": len(c.parts), "nets": len(c.nets), "rails": len(rails), "blocks": len(blocks),
                    "buses": sorted(buses)},
        "rails": rails,
        "blocks": blocks,
        "buses": list(buses.values()),
        "interfaces": sorted((n for row in buses.values() for n in row["nets"]), key=natural_key),
        "explanation": explanation,
        "unexplained": unexplained,
        "notes": ["Roles are inferred from references, values, descriptions, pin names and wiring: check them "
                  "against the schematic. circuit_around shows what a part or net is wired to."],
    }
