"""Questions about a design's parts and nets, answered from its netlist.

`schematic_netlist` hands over the whole design. These answer narrower
questions in one call each: which parts match a description or a value range
(`find_parts`), and what is wired to a part or a net, a few hops out
(`circuit_around`). Both read kicad-cli's netlist of the root schematic, so
they see every sheet of the hierarchy, with each part's sheet, description,
keywords and fields, and each pin's name and electrical type.

Ground and supply nets join nearly everything, so `circuit_around` does not
walk through them, nor through nets wider than `max_fanout` pins: it names
them as the boundary instead.
"""

from __future__ import annotations

import fnmatch
import re
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

from . import cli as kcli
from .errors import ToolInputError


@dataclass
class Node:
    reference: str
    pin: str
    function: str
    type: str


@dataclass
class Net:
    name: str
    net_class: str
    nodes: list[Node]


@dataclass
class Part:
    reference: str
    value: str
    footprint: str
    lib_id: str
    description: str
    keywords: str
    sheet: str
    fields: dict[str, str]
    pins: dict[str, tuple[str, str]] = field(default_factory=dict)  # number -> (name, type), from the library

    def summary(self) -> dict:
        out = {"reference": self.reference, "value": self.value, "sheet": self.sheet}
        if self.description:
            out["description"] = self.description
        if self.footprint:
            out["footprint"] = self.footprint
        out["lib_id"] = self.lib_id
        extra = {k: v for k, v in self.fields.items()
                 if v and k not in ("Footprint", "Datasheet", "Description", "Value", "Reference")}
        if extra:
            out["fields"] = extra
        return out


@dataclass
class Circuit:
    source: str
    parts: dict[str, Part]
    nets: dict[str, Net]
    pin_nets: dict[str, dict[str, str]]  # reference -> pin -> net name

    @classmethod
    def from_xml(cls, path: str | Path) -> Circuit:
        root = ET.parse(path).getroot()
        lib_pins: dict[tuple[str, str], dict[str, tuple[str, str]]] = {}
        lib_desc: dict[tuple[str, str], str] = {}
        for lp in root.findall("./libparts/libpart"):
            key = (lp.get("lib", ""), lp.get("part", ""))
            lib_pins[key] = {p.get("num", ""): (p.get("name", ""), p.get("type", ""))
                             for p in lp.findall("./pins/pin")}
            lib_desc[key] = (lp.findtext("description") or "").strip()
        parts = {}
        for comp in root.findall("./components/comp"):
            src = comp.find("libsource")
            key = (src.get("lib", ""), src.get("part", "")) if src is not None else ("", "")
            props = {p.get("name", ""): p.get("value", "") for p in comp.findall("property")}
            fields = {f.get("name", ""): (f.text or "").strip() for f in comp.findall("./fields/field")}
            sheet = comp.find("sheetpath")
            desc = (fields.get("Description") or (src.get("description", "") if src is not None else "")
                    or props.get("ki_description", "") or lib_desc.get(key, ""))
            ref = comp.get("ref", "")
            parts[ref] = Part(
                reference=ref,
                value=(comp.findtext("value") or "").strip(),
                footprint=(comp.findtext("footprint") or "").strip(),
                lib_id=f"{key[0]}:{key[1]}" if key[0] else key[1],
                description=desc,
                keywords=props.get("ki_keywords", ""),
                sheet=sheet.get("names", "/") if sheet is not None else "/",
                fields=fields,
                pins=dict(lib_pins.get(key, {})),
            )
        nets, pin_nets = {}, {}
        for n in root.findall("./nets/net"):
            name = n.get("name", "")
            if name.startswith("unconnected-"):
                continue  # one free pin: shown as a pin with no net
            nodes = [Node(e.get("ref", ""), e.get("pin", ""), e.get("pinfunction", ""), e.get("pintype", ""))
                     for e in n.findall("node")]
            nets[name] = Net(name, n.get("class", ""), nodes)
            for nd in nodes:
                pin_nets.setdefault(nd.reference, {})[nd.pin] = name
        return cls(str(path), parts, nets, pin_nets)


_CACHE: dict[tuple, Circuit] = {}


def _stamp(src: Path) -> tuple:
    """What the cached netlist depends on: every sheet of the hierarchy, wherever its file is.

    Sub-sheets often live in a folder of their own (sheets/power.kicad_sch) or outside the
    project folder (../common/psu.kicad_sch), so the sheets are found from the root sheet's
    (sheetfile ...) entries, followed down the hierarchy, not from the root sheet's folder."""
    seen: dict[Path, int] = {}
    todo = [src]
    while todo:
        p = todo.pop()
        if p in seen:
            continue
        try:
            st = p.stat()
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            seen[p] = -1
            continue
        seen[p] = st.st_mtime_ns ^ st.st_size
        for m in _SHEETFILE.finditer(text):
            name = m.group(1).replace("\\\\", "\\").replace("\\\"", "\"")
            todo.append((p.parent / name).resolve())
    return tuple(sorted((str(k), v) for k, v in seen.items()))


_SHEETFILE = re.compile(r'\(property\s+"Sheetfile"\s+"((?:[^"\\]|\\.)*)"')


def load(install, schematic: str | Path, variant: str | None = None) -> Circuit:
    """The netlist of `schematic` (its whole hierarchy), cached until a .kicad_sch beside it changes."""
    src = Path(schematic).resolve()
    if not src.is_file() or src.suffix != ".kicad_sch":
        raise ToolInputError(f"Not a schematic file: {schematic}",
                             remedy="Pass the project's root .kicad_sch (find_project_files lists it).")
    key = (str(src), variant, _stamp(src))
    if key in _CACHE:
        return _CACHE[key]
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-netlist-") as tmp:
        out = Path(tmp) / "netlist.xml"
        result = kcli.export_netlist(install, src, output=out, variant=variant)
        if not result.get("output_file"):
            raise ToolInputError(f"kicad-cli could not netlist {src.name}: "
                                 f"{(result.get('stderr') or result.get('stdout') or '').strip()[:500]}",
                                 remedy="Check that the schematic opens in KiCad 10; run_erc may say more.")
        circuit = Circuit.from_xml(out)
    circuit.source = str(src)
    for k in [k for k in list(_CACHE) if k[0] == str(src)]:  # list(): catalog_projects loads in threads
        _CACHE.pop(k, None)
    _CACHE[key] = circuit
    return circuit


# --- values ---------------------------------------------------------------------

_MULT = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1.0,
         "r": 1.0, "k": 1e3, "M": 1e6, "G": 1e9}
_VALUE = re.compile(r"^\s*(?:(\d+)(?:[.,](\d+))?\s*([pnuµμmkKMGRr]?)(\d*)|([Rr])(\d+))")


def parse_value(text: str) -> float | None:
    """The number in a part value, in base units: "4K99" 4990, "0R01" 0.01, "10m" 0.01, "100n" 1e-7.

    "M" is mega and "m" milli, as KiCad writes them. None when the value does
    not start with a number ("PTC 500mA", "ESP32-S3").
    """
    m = _VALUE.match(text or "")
    if not m:
        return None
    if m.group(5):  # "R010": 0.010
        return float("0." + m.group(6))
    whole, frac, unit, tail = m.group(1), m.group(2), m.group(3), m.group(4)
    if frac and tail:
        return None
    key = unit if unit in ("M", "m") else unit.lower()
    mult = _MULT.get(key)
    if mult is None:
        return None
    digits = f"{whole}.{frac or tail or '0'}"
    return float(digits) * mult


# --- find_parts --------------------------------------------------------------------

def _haystack(p: Part) -> dict[str, str]:
    out = {"reference": p.reference, "value": p.value, "footprint": p.footprint, "lib_id": p.lib_id,
           "description": p.description, "keywords": p.keywords, "sheet": p.sheet}
    for k, v in p.fields.items():
        if v and k not in ("Footprint", "Description", "Value"):
            out[f"field:{k}"] = v
    return out


def _term_hits(term: str, hay: dict[str, str]) -> list[str]:
    t = term.lower()
    wild = any(c in t for c in "*?[")
    return [k for k, v in hay.items()
            if (fnmatch.fnmatchcase(v.lower(), t) if wild else t in v.lower())]


def find_parts(c: Circuit, query: str | None = None, reference: str | None = None,
               sheet: str | None = None, min_value: float | None = None, max_value: float | None = None,
               net: str | None = None, limit: int = 50) -> dict:
    terms = (query or "").split()
    rows = []
    for ref in sorted(c.parts, key=natural_key):
        p = c.parts[ref]
        if reference and not fnmatch.fnmatchcase(ref, reference):
            continue
        if sheet and not fnmatch.fnmatchcase(p.sheet.lower(), _globish(sheet.lower())):
            continue
        if min_value is not None or max_value is not None:
            v = parse_value(p.value)
            if v is None or (min_value is not None and v < min_value) or (max_value is not None and v > max_value):
                continue
        nets_of = c.pin_nets.get(ref, {})
        if net and not any(_net_matches(n, net) for n in nets_of.values()):
            continue
        hay = _haystack(p)
        hits = {t: _term_hits(t, hay) for t in terms}
        score = sum(1 for h in hits.values() if h)
        if terms and score == 0:
            continue
        row = p.summary()
        if terms:
            row["matched"] = sorted({k for h in hits.values() for k in h})
            row["_score"] = score
        row["nets"] = {pin: nets_of[pin] for pin in sorted(nets_of, key=natural_key)}
        rows.append(row)
    if terms:
        rows.sort(key=lambda r: -r["_score"])
        for r in rows:
            r.pop("_score")
    out = {"source": c.source, "count": len(rows), "parts": rows[:limit]}
    if len(rows) > limit:
        out["truncated"] = True
        out["notes"] = [f"{len(rows) - limit} more; narrow with reference, sheet, value bounds or more terms."]
    if not rows and terms:
        out["notes"] = ["Nothing matched every way tried. Terms match reference, value, footprint, lib_id, "
                        "description, keywords, sheet and fields as substrings (or globs with *); "
                        "try min_value/max_value for a value range, e.g. max_value=0.1 with reference='R*' "
                        "for low-ohm (shunt) resistors."]
    return out


# --- circuit_around -------------------------------------------------------------------

_VOLT = r"[+-]?\d+(?:[.V]\d+)?V?"
_POWER = re.compile(
    rf"^(?:/.*/)?(?:{_VOLT}|(?:[ADP]?GND[ADP]?|VSS|VEE|VCC|VDD|VBUS|VBAT|VIN|VSYS|VMOT|EARTH|PE)"
    rf"(?:_?{_VOLT})?)$", re.IGNORECASE)


def is_power(net: Net) -> bool:
    if _POWER.match(net.name):
        return True
    types = {n.type for n in net.nodes}
    return "power_out" in types or ("power_in" in types and len(net.nodes) > 4)


def natural_key(s: str):
    return [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", s)]


def _globish(s: str) -> str:
    return s if any(ch in s for ch in "*?[") else f"*{s}*"


def _net_matches(name: str, pattern: str) -> bool:
    if any(ch in pattern for ch in "*?["):
        return fnmatch.fnmatchcase(name, pattern) or fnmatch.fnmatchcase(name.rsplit("/", 1)[-1], pattern)
    return name == pattern or ("/" not in pattern and name.rsplit("/", 1)[-1] == pattern)


def _resolve_net(c: Circuit, pattern: str) -> str:
    if pattern in c.nets:
        return pattern
    found = sorted(n for n in c.nets if _net_matches(n, pattern))
    if len(found) == 1:
        return found[0]
    if not found:
        close = sorted(n for n in c.nets if pattern.lower().strip("/") in n.lower())[:15]
        raise ToolInputError(f"No net named {pattern!r}.",
                             remedy=f"Nets with that in their name: {close}" if close
                             else "find_parts or schematic_netlist list the net names.")
    raise ToolInputError(f"{pattern!r} matches {len(found)} nets: {found[:15]}",
                         remedy="Give the full hierarchical name.")


def _node_text(c: Circuit, n: Node) -> str:
    p = c.parts.get(n.reference)
    name = n.function or (p.pins.get(n.pin, ("", ""))[0] if p else "")
    bits = [f"{n.reference}.{n.pin}"]
    if name and name != n.pin:
        bits.append(f"({name})")
    if p and p.value:
        bits.append(p.value)
    return " ".join(bits)


def circuit_around(c: Circuit, reference: str | None = None, net: str | None = None, hops: int = 1,
                   max_fanout: int = 12, include_power: bool = False, limit: int = 120) -> dict:
    if bool(reference) == bool(net):
        raise ToolInputError("Give either `reference` or `net`.")
    if hops < 1:
        raise ToolInputError("`hops` must be 1 or more.")

    def stop_reason(name: str) -> str | None:
        n = c.nets[name]
        if not include_power and is_power(n):
            return "power"
        if len(n.nodes) > max_fanout:
            return "wide"
        return None

    seen_parts: dict[str, int] = {}
    seen_nets: dict[str, int] = {}
    boundary: dict[str, str] = {}
    if reference:
        if reference not in c.parts:
            close = sorted((r for r in c.parts if r.lower().startswith(reference.rstrip("0123456789").lower())),
                           key=natural_key)[:20]
            raise ToolInputError(f"No part {reference!r} in the design.",
                                 remedy=f"Parts with that prefix: {close}" if close else "find_parts lists parts.")
        seen_parts[reference] = 0
        frontier = []
        for pin_net in c.pin_nets.get(reference, {}).values():
            why = stop_reason(pin_net)
            if why:
                boundary[pin_net] = why
            elif pin_net not in seen_nets:
                seen_nets[pin_net] = 1
                frontier.append(pin_net)
    else:
        start = _resolve_net(c, net)
        seen_nets[start] = 1
        frontier = [start]  # the asked-for net is walked even when it is a supply

    for hop in range(1, hops + 1):
        new_parts = []
        for name in frontier:
            for nd in c.nets[name].nodes:
                if nd.reference not in seen_parts:
                    seen_parts[nd.reference] = hop
                    new_parts.append(nd.reference)
        if hop == hops:
            break
        frontier = []
        for ref in new_parts:
            for pin_net in c.pin_nets.get(ref, {}).values():
                if pin_net in seen_nets or pin_net in boundary:
                    continue
                why = stop_reason(pin_net)
                if why:
                    boundary[pin_net] = why
                else:
                    seen_nets[pin_net] = hop + 1
                    frontier.append(pin_net)

    # Every net a found part touches, beyond the walked ones, is named so the edge is visible.
    for ref in seen_parts:
        for pin_net in c.pin_nets.get(ref, {}).values():
            if pin_net not in seen_nets and pin_net not in boundary:
                boundary[pin_net] = stop_reason(pin_net) or "beyond hops"

    nets_out = []
    for name in sorted(seen_nets, key=lambda n: (seen_nets[n], n)):
        n = c.nets[name]
        nets_out.append({"name": name, "class": n.net_class, "hop": seen_nets[name],
                         "pins": [_node_text(c, nd) for nd in sorted(n.nodes, key=lambda x: natural_key(x.reference))]})

    parts_out = []
    for ref in sorted(seen_parts, key=lambda r: (seen_parts[r], natural_key(r))):
        p = c.parts.get(ref)
        row = p.summary() if p else {"reference": ref}
        row["hop"] = seen_parts[ref]
        pins = c.pin_nets.get(ref, {})
        lib = p.pins if p else {}
        if ref == reference:
            numbers = sorted(set(lib) | set(pins), key=natural_key)
        else:
            numbers = sorted((pn for pn, nn in pins.items() if nn in seen_nets), key=natural_key)
        row["pins"] = [
            {"pin": pn, **({"name": lib[pn][0]} if lib.get(pn, ("", ""))[0] else {}),
             **({"type": lib[pn][1]} if pn in lib else {}),
             "net": pins.get(pn) or "(unconnected)"}
            for pn in numbers
        ]
        others = len(pins) - len(row["pins"]) if ref != reference else 0
        if others > 0:
            row["other_pins"] = others
        parts_out.append(row)

    out = {
        "source": c.source,
        "center": reference or nets_out[0]["name"],
        "hops": hops,
        "part_count": len(parts_out),
        "net_count": len(nets_out),
        "parts": parts_out[:limit],
        "nets": nets_out,
        "boundary": [{"net": n, "why": why, "pin_count": len(c.nets[n].nodes)}
                     for n, why in sorted(boundary.items())],
    }
    if len(parts_out) > limit:
        out["truncated"] = True
    out["notes"] = ["Nets in `boundary` are not followed: 'power' are supplies and grounds, 'wide' have more "
                    "than max_fanout pins, 'beyond hops' lie past the last hop. Call again on one of them "
                    "(net=...) to see what it joins."]
    return out
