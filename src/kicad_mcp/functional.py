"""Functional rows for single-sheet layout."""
import re
from collections import defaultdict


def role(symbol):
    prefix = symbol.reference.upper().rstrip("0123456789?")
    name = f"{symbol.lib_id} {symbol.value}".upper()
    if prefix in {"J", "P", "CN"} or "CONNECTOR" in name:
        return "connector"
    if prefix in {"F", "D", "RV", "TVS"} or re.search("FUSE|TVS|VARISTOR", name):
        return "protection"
    if prefix in {"L", "FB", "FL"} or "FERRITE" in name:
        return "filter"
    if prefix in {"C", "CP"}:
        return "capacitor"
    if re.search("REGULATOR|LDO|BUCK|DCDC|78[ML]?[0-9]{2}|1117|LM2596", name):
        return "regulator"
    return "other"


def functional_cells(symbols, nets, columns):
    """Yield (row, column, symbol). Keep independent supplies on separate rows."""
    by_ref = defaultdict(list)
    rails = defaultdict(set)
    functions = defaultdict(dict)
    for sym in symbols:
        by_ref[sym.reference].append(sym)
    for net in nets:
        name = net["name"]
        if name.upper().split("/")[-1] in {"GND", "AGND", "DGND", "PGND", "VSS", "0V", "0"}:
            continue
        for node in net["nodes"]:
            ref = node["reference"]
            rails[ref].add(name)
            functions[ref][name] = node.get("function", "").upper()

    stages = ["connector", "protection", "filter", "regulator", "other", "capacitor"]
    roles = {ref: role(parts[0]) for ref, parts in by_ref.items()}
    for ref, pins in functions.items():
        if roles.get(ref) == "other" and {"VIN", "VOUT"} <= set(pins.values()):
            roles[ref] = "regulator"

    pending = set(by_ref)
    row = 0
    loose = []
    while pending:
        group = []
        seen = set()
        recent = set()
        while pending:
            candidates = [r for r in pending if not group or rails[r] & seen]
            if not candidates:
                break
            ref = min(candidates, key=lambda r: (
                stages.index(roles[r]), -len(rails[r] & recent), r))
            pending.remove(ref)
            group.extend(by_ref[ref])
            recent = rails[ref]
            seen.update(recent)
        if not any(roles[p.reference] in stages[:4] for p in group):
            loose.extend(group)
            continue

        line = [p for p in group if roles[p.reference] != "capacitor"]
        line.sort(key=lambda p: stages.index(roles[p.reference]))
        for col, part in enumerate(line):
            yield row, col, part
        depths = defaultdict(int)
        for part in (p for p in group if roles[p.reference] == "capacitor"):
            # Prefer the regulator over other parts sharing the same supply.
            choices = [(roles[p.reference] != "regulator", i, net)
                       for i, p in enumerate(line)
                       for net in rails[p.reference] & rails[part.reference]]
            col = len(line) - 1
            if choices:
                _, col, net = min(choices)
                anchor = line[col].reference
                if roles[anchor] == "regulator":
                    pin = functions[anchor][net]
                    if pin in {"OUT", "VO", "VOUT"}:
                        col += 1
                    elif pin in {"IN", "VI", "VIN"}:
                        col = max(0, col - 1)
            depths[col] += 1
            yield row + depths[col], col, part
        row += 1 + max(depths.values(), default=0)

    for i, part in enumerate(loose):
        yield row + i // columns, i % columns, part
