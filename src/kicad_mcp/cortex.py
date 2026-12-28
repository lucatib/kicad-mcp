"""GPIO names and reversible C diagnostic bindings for Cortex-M boards."""
import re
from collections import defaultdict
from copy import deepcopy

from . import cortex_boards, module_ports
from .errors import ToolInputError


def pin(function):
    """Return original pad function, logical bank, bit. Never use a package number."""
    found = set()
    for name in function.upper().split("/"):
        name = name.strip()
        alpha = re.fullmatch(r"(?:PT?([A-Z])|R([A-HJK]))(\d{1,2})", name)     # PIC writes RB0
        numeric = re.fullmatch(r"(?:PIO|P)(\d{1,2})[._](\d{1,2})", name)
        bracket = re.fullmatch(r"P(\d{1,2})\[(\d{1,2})\]", name)
        single = re.fullmatch(r"(?:GPIO_?|GP|DIO_?)(\d{1,3})", name)
        if alpha:
            bank, bit = ord(alpha[1] or alpha[2])-65, int(alpha[3])
        elif numeric or bracket:
            bank, bit = map(int, (numeric or bracket).groups())
        elif single:
            bank, bit = divmod(int(single[1]), 32)
        else:
            continue
        if bank < 32 and bit < 32:
            found.add((name, bank, bit))
    return next(iter(found)) if len(found) == 1 else None


BINDING = re.compile(r'CM_PIN\(\s*"([A-Za-z0-9._\[\]]+)"\s*,\s*(\d+)\s*,\s*(\d+)\s*,\s*([A-Z0-9_]+)\s*\)')


def literal(value):
    m = BINDING.fullmatch(value)
    if not m:
        return None
    if pin(m[1]) != (m[1], int(m[2]), int(m[3])):
        raise ToolInputError(f"Inconsistent Cortex-M pin binding for {m[1]}.")
    return m[1]


# one bit of a PIC register, as XC8 and MPLAB Code Configurator write it
PIC_REGISTER = re.compile(r"(?:(?:PORT([A-K])bits\.R\1|LAT([A-K])bits\.LAT\2|TRIS([A-K])bits\.TRIS\3|"
                          r"WPU([A-K])bits\.WPU\4|ANSEL([A-K])bits\.ANS(?:EL)?\5)(\d{1,2})|"
                          r"(?:GPIObits\.GP|TRISIObits\.TRISIO)(\d))")


def notation(value):
    """A vendor's way of writing one pin as this module's: PORT_PA17 -> PA17, (25u) -> 25."""
    if m := re.fullmatch(r"\(\s*(\w+)\s*\)", value):
        value = m[1]
    if m := re.fullmatch(r"(\d+)[uU]?[lL]?", value):
        return m[1]
    if m := PIC_REGISTER.fullmatch(value):
        return f"GP{m[7]}" if m[7] else f"R{next(filter(None, m.groups()[:5]))}{m[6]}"
    if m := re.fullmatch(r"_(?:LAT|R|TRIS)([A-K])(\d{1,2})", value):              # XC16
        return f"R{m[1]}{m[2]}"
    if m := re.fullmatch(r"(?:PORT|PIN|DD)([A-L])([0-7])", value):                # avr-libc
        return f"P{m[1]}{m[2]}"
    if m := re.fullmatch(r"_BV\(\s*(P[A-L][0-7])\s*\)|\(\s*1[uU]?\s*<<\s*(P[A-L][0-7])\s*\)", value):
        return m[1] or m[2]
    if m := re.fullmatch(r"NRF_GPIO_PIN_MAP\(\s*(\d+)\s*,\s*(\d+)\s*\)", value):
        if int(m[2]) > 31:
            raise ToolInputError("Nordic GPIO index must be 0 through 31.")
        return f"P{m[1]}.{int(m[2]):02}"
    if m := re.fullmatch(r"GPIO\(\s*GPIO_PORT([A-Z])\s*,\s*(\d+)\s*\)", value):
        return f"P{m[1]}{int(m[2]):02}"
    if m := re.fullmatch(r"(?:PORT_PIN_|PORT_|PIN_)?((?:P|PT|PIO)(?:[A-Z]|\d{1,2}[._])\d{1,2}|P\d{1,2}\[\d{1,2}\])",
                         value, re.I):
        return m[1].upper()
    return value


PORT_MACRO = re.compile(r"(.+?)_(?:GPIO_PORT|PORT|GPIO|DDR)")
PIN_MACRO = re.compile(r"(.+?)_(?:GPIO_PIN|PIN)")


def _port(value):
    m = re.fullmatch(r"(?:gpioPort|(?:GPIO_)?PORT|GPIO|PT|DDR)([A-Z])|(?:(?:LPC_)?GPIO|NRF_P)?(\d)", value)
    return (m[1] or m[2]) if m else None


def port_pairs(found):
    """Pins split over a port macro and a bit number, as LED_PORT gpioPortA and LED_PIN 5.

    Returns [(pin, name)] and the lines read that way or not understood. A bit
    number must never pass for a GPIO number because its port was not recognised.
    """
    ports = defaultdict(list)
    for number, key, value in found:
        if m := PORT_MACRO.fullmatch(key):
            ports[m[1]].append((number, _port(value)))
    pairs, lines = [], {"read": set(), "unknown": set()}
    for number, key, value in found:
        m = PIN_MACRO.fullmatch(key)
        if mask := re.fullmatch(r"PIN([0-7])_b[mp]", value):    # AVR: a bit of the port beside it
            value = mask[1]
        if not m or not value.isdigit() or m[1] not in ports:
            continue
        banks = {bank for _, bank in ports[m[1]]}
        bank = banks.pop() if len(banks) == 1 else None
        good = bank is not None and int(value) < 32
        lines["read" if good else "unknown"].update({number, *(n for n, _ in ports[m[1]])})
        if good:
            pairs.append((f"P{bank}.{int(value)}" if bank.isdigit() else f"P{bank}{int(value)}", m[1]))
    return pairs, lines


def vendor_mode(code, net):
    """OUTPUT or INPUT_PULLUP when a vendor SDK call configures or uses `net` so, else None."""
    one = rf"(?:PIN_{net}|{net}_(?:GPIO_)?PIN)"
    two = rf"{net}_(?:GPIO_PORT|PORT|GPIO)\s*,\s*{net}_(?:GPIO_)?PIN"
    drives = (rf"gpio_set_dir\(\s*{one}\s*,\s*(?:GPIO_OUT|true|1)\s*\)",
              rf"nrf_gpio_cfg_output\(\s*{one}\s*\)",
              rf"gpio_set_pin_direction\(\s*{one}\s*,\s*GPIO_DIRECTION_OUT\s*\)",
              rf"GPIO_PinModeSet\(\s*{two}\s*,\s*gpioModePushPull\b",
              rf"GPIO_PinWrite\(\s*{two}\b",
              rf"GPIO_Port(?:Toggle|Set|Clear)\(\s*{net}_GPIO\s*,\s*1[uU]?\s*<<\s*{net}_(?:GPIO_)?PIN\b",
              rf"Chip_GPIO_SetPinDIROutput\(\s*\w+\s*,\s*{two}\s*\)")
    # Microchip: MCC pin functions, XC8 TRIS and avr-libc registers
    calls = (rf"{net}_(?:SetDigitalOutput|SetHigh|SetLow|Toggle)\s*\(", rf"{net}_TRIS\s*=\s*0\b",
             rf"(?:{net}_DDR|DDR[A-L])\s*\|=[^;]*\b{net}_PIN\b")
    pulls = (rf"gpio_pull_up\(\s*{one}\s*\)",
             rf"nrf_gpio_cfg_input\(\s*{one}\s*,\s*NRF_GPIO_PIN_PULLUP\s*\)",
             rf"gpio_set_pin_pull_mode\(\s*{one}\s*,\s*GPIO_PULL_UP\s*\)",
             rf"GPIO_PinModeSet\(\s*{two}\s*,\s*gpioModeInputPull(?:Filter)?\s*,\s*1\s*\)",
             rf"GPIO_PinRead\(\s*{two}\s*\)",
             rf"Chip_IOCON_PinMux\(\s*\w+\s*,\s*{two}\s*,\s*IOCON_MODE_PULLUP\b")
    used = re.sub(r"(?m)^[ \t]*#[ \t]*define\b(?:.*\\\n)*.*$", "", code)     # MCC defines all of them per pin
    avr_in = (rf"(?:{net}_DDR|DDR[A-L])\s*&=\s*~[^;]*\b{net}_PIN\b",
              rf"(?:{net}_PORT|PORT[A-L])\s*\|=[^;]*\b{net}_PIN\b")
    out = (any(re.search(r"\b" + p, code, re.I) for p in drives)
           or any(re.search(r"\b" + p, used, re.I) for p in calls))
    pulled = (any(re.search(r"\b" + p, code, re.I) for p in pulls)
              or any(re.search(rf"\b{net}{p}", used, re.I) for p in (r"_SetPullup\s*\(", r"_WPU\s*=\s*1\b"))
              or all(re.search(r"\b" + p, used, re.I) for p in avr_in))
    if out == pulled:
        return None
    return "OUTPUT" if out else "INPUT_PULLUP"


def _style(label):
    """Notations that name a pin the same way: PA5 and PTA5, P1.18 and P1[18], GPIO25 alone."""
    return "letter" if re.match(r"(?:PT?|R)[A-Z]\d", label) else "port" if re.match(r"P(?:IO)?\d", label) else "number"


def resolve(assignments, pins, lib_id=""):
    """The symbol's own pin names for `assignments`, matched by port and bit, without guessing banks."""
    by_name = defaultdict(list)
    for p in pins:
        parsed = pin(p.name)
        if parsed:
            by_name[_style(parsed[0]), parsed[1], parsed[2]].append(p.name)
    result = {}
    for key, net in assignments.items():
        parsed = pin(key)
        style = _style(parsed[0]) if parsed else None
        if style == "number" and lib_id.startswith("MCU_Nordic:"):
            style = "port"  # Nordic counts P1.00 as 32
        matches = by_name.get((style, *parsed[1:]), []) if parsed else []
        if len(matches) > 1:
            raise ToolInputError(f"Ambiguous GPIO {key} in selected package.")
        name = matches[0] if matches else key
        if name in result:
            raise ToolInputError(f"Duplicate GPIO {key}.")
        result[name] = net
    return result


def detect(data, reference):
    from .peripherals import detect as topology
    normalized = deepcopy(data)
    labels = {}
    for net in normalized["nets"]:
        for node in net["nodes"]:
            if node["reference"] != reference:
                continue
            function = node["function"].upper()
            parsed = pin(function) or pin(function.removesuffix("_"+node["pin"].upper()))
            if parsed and not parsed[0].startswith("R"):     # a PIC is not a Cortex-M
                label, bank, bit = parsed
                key = bank*32+bit
                if key in labels and labels[key] != label:
                    raise ToolInputError(f"Ambiguous GPIO bank for {label}.")
                labels[key] = label
                node["function"] = f"GPIO{key}"
            else:
                node["function"] = ""
    devices, skipped = topology(normalized, reference)
    for d in devices:
        d["gpio"] = labels[d["gpio"]]
    return devices, sorted(set(skipped))


def infer(code, result):
    """Restore the circuit contracts embedded in generated C pin declarations."""
    roles, parts, used = {}, [], set()
    for key, value in re.findall(r"(?m)^[ \t]*#\s*define\s+PIN_(\w+)\s+(CM_PIN\(.*?\))", code):
        m = BINDING.fullmatch(value)
        if not m or result["assignments"].get(literal(value)) != key:
            raise ToolInputError(f"Invalid Cortex-M declaration for {key}.")
        role = m[4]
        if role == "GPIO":
            continue
        if role in roles:
            raise ToolInputError(f"Duplicate role {role}.")
        roles[role] = key
    for role, name in roles.items():
        base = re.sub(r"_\d+$", "", role)
        if base in ("LED", "LED_LOW"):
            mid = "CM_LINK_"+name
            if mid in result["assignments"].values():
                raise ToolInputError(f"Reserved net {mid} already used.")
            led = {"1": "GND", "2": mid} if base == "LED" else {"1": mid, "2": "+3V3"}
            parts.extend([("Device:R", "1k", {"1": name, "2": mid}), ("Device:LED", "LED", led)])
        elif base == "BUTTON":
            parts.append(("Switch:SW_Push", "SW_Push", {"1": name, "2": "GND"}))
        elif base == "POT":
            parts.append(("Device:R_Potentiometer", "10k", {"1": "+3V3", "2": name, "3": "GND"}))
        elif base == "DHT22":
            parts.extend([("Connector_Generic:Conn_01x04", "DHT22", {"1": "+3V3", "2": name, "4": "GND"}),
                          ("Device:R", "10k", {"1": name, "2": "+3V3"})])
        else:
            continue
        used.add(name)
    if {"SDA", "SCL"} <= roles.keys():
        pair = [roles["SDA"], roles["SCL"]]
        modules = []
        for model, addresses in module_ports.I2C.items():
            hits = re.findall(rf"(?m)^#define CM_{model}_ADDR (0x[0-9A-Fa-f]+)$", code)
            if hits:
                if len(hits) != 1 or int(hits[0], 16) not in addresses:
                    raise ToolInputError(f"Unsupported address for {model}.")
                modules.append(module_ports.header(f"{model}_0x{int(hits[0],16):02X}", ["GND", "+3V3", *pair]))
        parts.extend(modules or [module_ports.header("I2C", ["GND", "+3V3", *pair])])
        parts.extend(("Device:R", "4.7k", {"1": n, "2": "+3V3"}) for n in pair)
        used.update(pair)
    for model, order in module_ports.PORTS.items():
        signals = [k.upper() for k in order if k.islower()]
        if model.startswith("RELAY"):
            signals = [model]
        if not set(signals) <= roles.keys():
            continue
        names = [roles[k] for k in signals]
        it = iter(names)
        pins = [next(it) if k.islower() else k for k in order]
        value = model
        if model == "UART":
            baud = re.search(r"(?m)^#define CM_UART_BAUD ([1-9]\d{2,6})$", code)
            if not baud:
                raise ToolInputError("Missing CM_UART_BAUD.")
            value += "_"+baud[1]
        parts.append(module_ports.header(value, pins))
        if model == "SPI" or model.startswith("RELAY") or model == "H_BRIDGE":
            for n in (names[-1:] if model == "SPI" else names):
                rail = "+3V3" if model in ("SPI", "RELAY_LOW") else "GND"
                parts.append(("Device:R", "10k", {"1": n, "2": rail}))
        used.update(names)
    if {"RELAY_LOW", "RELAY_HIGH", "SERVO"} & roles.keys():
        parts.append(module_ports.header("ACTUATOR_SUPPLY", ["GND", "+5V"]))
    if {"MOTOR_IN1", "MOTOR_IN2"} <= roles.keys():
        parts.append(module_ports.header("MOTOR_SUPPLY", ["GND", "VMOTOR"]))
    return dict(result, parts=parts, unresolved=sorted(set(result["assignments"].values())-used),
                assumptions="3.3 V logic and standard module headers. Review supplies, pull-ups, polarity and pin mux.")

PRELUDE = """/* C11. Link the board adapter for the chosen MCU and verify pin mux. */
#include <stdint.h>
#include <stddef.h>
#define CM_PIN(label,bank,bit,role) ((bank)*32u+(bit))
"""

API = """
/* Board contract. Bus functions return zero on success, negative on failure. */
void cm_output(unsigned pin, int initial);
void cm_write(unsigned pin, int value);
void cm_input_pullup(unsigned pin);
int cm_read(unsigned pin);
int cm_adc(unsigned pin);
int cm_i2c(unsigned sda, unsigned scl, unsigned address,
           const uint8_t *tx, size_t nt, uint8_t *rx, size_t nr);
int cm_spi(unsigned sck, unsigned miso, unsigned mosi, unsigned cs,
           const uint8_t *tx, uint8_t *rx, size_t count);
int cm_uart(unsigned tx, unsigned rx, unsigned baud, uint8_t *data, size_t length, int send);
int cm_pwm(unsigned pin, unsigned period_us, unsigned pulse_us);
void cm_wait_us(unsigned us);
void cm_sleep(unsigned ms);
"""

DHT = """
static int cm_level(unsigned pin, int level) {
    for (unsigned i = 0; i < 100; ++i) {
        if (cm_read(pin) == level) return 0;
        cm_wait_us(1);
    }
    return -1;
}

int cm_dht22(unsigned pin, int *temperature_x10, unsigned *humidity_x10) {
    uint8_t bytes[5] = {0};
    cm_output(pin, 0);
    cm_sleep(2);
    cm_input_pullup(pin);
    if (cm_level(pin, 0) || cm_level(pin, 1) || cm_level(pin, 0)) return -1;
    for (unsigned i = 0; i < 40; ++i) {
        if (cm_level(pin, 1)) return -1;
        cm_wait_us(38);
        int bit = cm_read(pin);
        if (bit < 0 || cm_level(pin, 0)) return -1;
        bytes[i/8] = (uint8_t)((bytes[i/8] << 1) | bit);
    }
    if ((uint8_t)(bytes[0]+bytes[1]+bytes[2]+bytes[3]) != bytes[4]) return -2;
    *humidity_x10 = (bytes[0] << 8) | bytes[1];
    *temperature_x10 = ((bytes[2] & 127) << 8) | bytes[3];
    if (bytes[2] & 128) *temperature_x10 = -*temperature_x10;
    return 0;
}
"""

SHT = """
static int cm_crc_ok(const uint8_t *p) {
    uint8_t c = 255;
    for (int i = 0; i < 2; ++i) {
        c ^= p[i];
        for (int b = 0; b < 8; ++b) c = (uint8_t)((c << 1) ^ ((c & 128) ? 49 : 0));
    }
    return c == p[2];
}
int cm_sht31(int *temperature_x100, unsigned *humidity_x100) {
    const uint8_t cmd[] = {0x24,0};
    uint8_t data[6];
    if (cm_bus(CM_SHT31_ADDR, cmd, 2, NULL, 0)) return -1;
    cm_sleep(20);
    if (cm_bus(CM_SHT31_ADDR, NULL, 0, data, 6)) return -1;
    if (!cm_crc_ok(data) || !cm_crc_ok(data+3)) return -2;
    *temperature_x100 = ((data[0]*256+data[1])*17500/65535)-4500;
    *humidity_x100 = (data[3]*256+data[4])*10000/65535;
    return 0;
}
"""

LIGHT = """
int cm_bh1750(unsigned *lux) {
    uint8_t cmd = 0x20, data[2];
    if (cm_bus(CM_BH1750_ADDR, &cmd, 1, NULL, 0)) return -1;
    cm_sleep(185);
    if (cm_bus(CM_BH1750_ADDR, NULL, 0, data, 2)) return -1;
    *lux = (data[0]*256u+data[1])*5u/6u;
    return 0;
}
"""

OLED = """
/* 128x64 panel with its own charge pump. Call once, then send the eight pages. */
int cm_ssd1306_init(void) {
    static const uint8_t cmd[] = {0, 0xAE, 0xD5,0x80, 0xA8,0x3F, 0xD3,0, 0x40, 0x8D,0x14, 0x20,2, 0xA1, 0xC8,
                                  0xDA,0x12, 0x81,0xCF, 0xD9,0xF1, 0xDB,0x40, 0xA4, 0xA6, 0xAF};
    return cm_bus(CM_SSD1306_ADDR, cmd, sizeof cmd, NULL, 0);
}

int cm_ssd1306_page(unsigned page, const uint8_t pixels[128]) {
    if (page > 7) return -1;
    uint8_t cmd[] = {0,0x20,2,(uint8_t)(0xb0+page),0,0x10};
    uint8_t data[129] = {0x40};
    for (unsigned i=0; i<128; ++i) data[1+i] = pixels[i];
    if (cm_bus(CM_SSD1306_ADDR,cmd,sizeof cmd,NULL,0)) return -1;
    return cm_bus(CM_SSD1306_ADDR,data,sizeof data,NULL,0);
}
"""


def define(alias, physical, role):
    label, bank, bit = pin(physical)
    return f'#define PIN_{alias} CM_PIN("{label}", {bank}, {bit}, {role})'


def generate(data, reference):
    devices, skipped = detect(data, reference)
    if not devices:
        raise ToolInputError("No supported Cortex-M GPIO peripherals found.")
    declarations, init, loop, functions = [], [], [], []
    names, roles, count = set(), {}, defaultdict(int)
    for d in devices:
        kind = d["kind"]
        name = re.sub("[^A-Z0-9]+", "_", d["net"].upper()).strip("_")
        if not name or name in names:
            raise ToolInputError(f"Missing or ambiguous C name for {d['net']}.")
        names.add(name)
        role = d["module"] if kind == "relay" else kind.upper()
        if kind == "led" and not d["active_high"]:
            role = "LED_LOW"
        count[role] += 1
        if count[role] > 1:
            role += "_"+str(count[role])
        declarations.append(define(name, d["gpio"], role))
        p = roles[kind] = "PIN_"+name
        if kind == "button":
            declarations.append(f"volatile int pressed_{name};")
            init.append(f"cm_input_pullup({p});")
            loop.append(f"pressed_{name} = cm_read({p}) == 0;")
        elif kind == "led":
            off = int(not d["active_high"])
            init.append(f"cm_output({p}, {off});")
            loop.append(f"cm_write({p}, state ^ {off});")
        elif kind == "pot":
            declarations.append(f"volatile int adc_{name};")
            loop.append(f"adc_{name} = cm_adc({p});")
        elif kind == "dht22":
            if DHT not in functions:
                functions.append(DHT)
            functions.append(f"int read_{name}(int *t, unsigned *h) {{ return cm_dht22({p}, t, h); }}")
        elif kind == "relay":
            off = int(role == "RELAY_LOW")
            init.append(f"cm_output({p}, {off});")
            functions.append(f"void set_relay(int on) {{ cm_write({p}, (!!on) ^ {off}); }}")
        elif kind.startswith("motor_in"):
            init.append(f"cm_output({p}, 0);")
        elif kind == "servo":
            functions.append(f"""int set_servo_us(unsigned us) {{
    if (us < 1000 || us > 2000) return -1;
    return cm_pwm({p}, 20000, us);
}}""")
        elif kind == "tx":
            declarations.append(f'#define CM_UART_BAUD {d["baud"]}')
    if "motor_in1" in roles:
        a, b = roles["motor_in1"], roles["motor_in2"]
        functions.append(f"""void set_motor(int direction) {{
    cm_write({a}, 0);
    cm_write({b}, 0);
    cm_sleep(10);
    if (direction == 1) cm_write({a}, 1);
    if (direction == -1) cm_write({b}, 1);
}}""")
    if "tx" in roles:
        functions.append(f"""int serial_io(uint8_t *data, size_t length, int send) {{
    return cm_uart({roles['tx']}, {roles['rx']}, CM_UART_BAUD, data, length, send);
}}""")
    if "sck" in roles:
        args = ", ".join(roles[r] for r in ("sck","miso","mosi","cs"))
        functions.append(f"""int spi_transfer(const uint8_t *tx, uint8_t *rx, size_t n) {{
    return cm_spi({args}, tx, rx, n);
}}""")
    if "sda" in roles:
        functions.append(f"""int cm_bus(unsigned addr, const uint8_t *tx, size_t n, uint8_t *rx, size_t m) {{
    return cm_i2c({roles['sda']}, {roles['scl']}, addr, tx, n, rx, m);
}}""")
        for dev in next(d for d in devices if d["kind"] == "sda").get("modules", []):
            declarations.append(f'#define CM_{dev["model"]}_ADDR 0x{dev["address"]:02X}')
            functions.append({"SHT31": SHT, "BH1750": LIGHT, "SSD1306": OLED}[dev["model"]])
    body = [PRELUDE, *declarations, API, *functions, "void diagnostics_init(void) {",
            *("    "+stmt for stmt in init), "}", "", "void diagnostics_tick(void) {"]
    if "led" in roles:
        body.extend(["    static int state;", "    state ^= 1;"])
    body.extend([*("    "+stmt for stmt in loop), "}", ""])
    part = next((c.get("part") or "" for c in data["components"] if c["reference"] == reference), "")
    board = cortex_boards.adapter(part)
    if board is None:
        review = (f"No board adapter for {part or reference}: implement the cm_* functions with its SDK, "
                  "call diagnostics_init once and diagnostics_tick every 500 ms. ")
    else:
        review = "Write board['files'] beside diagnostics.c and run board['build']. " + board.pop("notes")
        analog = board.pop("adc_pins")
        for d in devices:
            if d["kind"] == "pot":
                label, bank, bit = pin(d["gpio"])
                if bank * 32 + bit not in analog:
                    review += f"cm_adc does not read {label} on this {board['family']}: it returns -1 there. "
        baud = next((d["baud"] for d in devices if d["kind"] == "tx"), 0)
        if baud > board["max_baud"]:
            review += f"{baud} baud is too fast for the software UART here (at most {board['max_baud']}): serial_io returns -1. "
    return dict(filename="diagnostics.c", content="\n".join(body), board=board, devices=devices, skipped=skipped,
                review=review + "Not tested on hardware. Verify mux, clock, voltages, polarity and bus addresses. "
                                "Sensors, buses and actuators require explicit calls.")
