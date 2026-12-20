"""Explicit limits and netlist-based design heuristics."""
import math
import re
from collections import defaultdict

from .errors import ToolInputError


def inspect(data, expected):
    by_ref = defaultdict(dict)
    problems, missing, blocks, buses = [], [], [], []
    for net in data["nets"]:
        name = net["name"]
        nodes = net["nodes"]
        if len(nodes) == 1 and not name.startswith("unconnected-"):
            problems.append(f"Single connection on {name}")
        for pin in nodes:
            key = pin["reference"]+"."+pin["pin"]
            by_ref[pin["reference"]][pin["pin"]] = name
            if key in expected and expected[key] != name:
                problems.append(f"{key} expected {expected[key]}, found {name}")
        if name.startswith("unconnected-"):
            continue
        if re.search(r"SDA|SCL|MOSI|MISO|UART|CAN[HL]|USB", name, re.I):
            buses.append(name)
            if re.search("SDA|SCL", name, re.I) and not any(p["reference"].startswith("R") for p in nodes):
                missing.append(f"Verify external or internal pull-up on {name}")
    for key in expected:
        ref, pin = key.rsplit(".", 1)
        if pin not in by_ref[ref]:
            problems.append(f"{key} absent")
    caps = [set(n.values()) for r, n in by_ref.items() if r.startswith("C")]
    ground = re.compile(r"(?:^|/)(?:AGND|DGND|GND|VSS)$", re.I)
    for part in data["components"]:
        ref = part["reference"]
        text = " ".join(part.get(k, "") for k in ("library", "part", "value"))
        kind = next((name for pattern, name in [
            ("MCU|STM32|ESP32|ATMEGA|RP2040", "microcontroller"),
            ("Regulator|Converter|LDO|Buck|Boost|LM78|7805|LT1373", "power supply"),
            ("Amplifier|OpAmp|LM358", "amplifier"),
            ("Interface|Connector|Transceiver|USB", "interface")]
            if re.search(pattern, text, re.I)), None)
        rails = set(by_ref[ref].values())
        if kind or ref.startswith(("U", "J")):
            blocks.append(dict(reference=ref, kind=kind or "unclassified", value=part["value"], nets=sorted(rails)))
        if ref.startswith("U"):
            for name in sorted(rails):
                if re.search(r"(?:^|/)(VDD(?:A|IO|_\d+V\d+)?|VCC|AVDD|VBAT|\+?\d+(?:\.\d+)?V\d*)$", name, re.I):
                    if not any(name in cap and any(map(ground.search, cap)) for cap in caps):
                        missing.append(f"Check bypass capacitor for {ref} on {name}")
    return dict(blocks=blocks, buses=buses, issues=problems, missing=missing)


def require_fields(row, keys):
    missing = sorted(set(keys) - row.keys())
    if missing:
        raise ToolInputError("Missing values: " + ", ".join(missing))


def budget(rails):
    rows = []
    for rail in rails:
        require_fields(rail, ("net", "voltage_v", "capacity_a", "loads_a"))
        v, capacity = rail["voltage_v"], rail["capacity_a"]
        load = sum(rail["loads_a"].values())
        margin = rail.get("margin", .2)
        if min(v, capacity) <= 0 or margin < 0 or any(i < 0 for i in rail["loads_a"].values()):
            raise ToolInputError("Invalid rail or load.")
        required = load*(1+margin)
        rows.append(dict(net=rail["net"], load_a=load, watts=load*v,
                         required_a=required, spare_a=capacity-required, ok=capacity >= required))
    return {"rails": rows, "total_load_w": sum(r["watts"] for r in rows)}


def voltage(links):
    rows = []
    for link in links:
        margins = {"high": link["voh_min"]-link["vih_min"], "low": link["vil_max"]-link["vol_max"],
                   "upper": link["abs_max"]-link["drive_max"], "lower": link["drive_min"]-link["abs_min"]}
        rows.append(dict(net=link["net"], margins_v=margins, ok=min(margins.values()) >= 0))
    return {"links": rows}


def calculate(kind, values):
    require_fields(values, {"divider": ("vin", "vout", "r_bottom"),
                            "pullup": ("vcc", "vol", "sink_a", "rise_s", "c_f"),
                            "filter": ("hz", "c_f"), "rc": ("tau_s", "c_f")}.get(kind, ()))
    if any(v <= 0 or not math.isfinite(v) for v in values.values()):
        raise ToolInputError("Use finite positive SI values.")
    if kind == "divider":
        if values["vin"] <= values["vout"]:
            raise ToolInputError("Output must be below input.")
        return {"r_top_ohm": values["r_bottom"]*(values["vin"]/values["vout"]-1)}
    if kind == "pullup":
        lo = (values["vcc"]-values["vol"])/values["sink_a"]
        hi = values["rise_s"]/(.8473*values["c_f"])
        return dict(min_ohm=lo, max_ohm=hi, feasible=0 < lo <= hi)
    if kind in {"filter", "rc"}:
        tau = values["tau_s"] if kind == "rc" else 1/(2*math.pi*values["hz"])
        return dict(tau_s=tau, r_ohm=tau/values["c_f"])
    raise ToolInputError("Use divider, pullup, filter or rc.")
