"""Do a part's listed values meet requirements given as exact values or ranges?

Distributors list values as text with units and conditions ("1.1mΩ@10V;1.6mΩ@4.5V").
A value that is missing, unreadable or in another unit is unknown, never a match.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from . import parts
from .errors import ToolInputError

_PREFIX = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "µ": 1e-6, "μ": 1e-6, "m": 1e-3, "": 1.0, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9}
_QUANTITY = re.compile(
    r"([-+±]?)\s*(\d+(?:[.,]\d+)*(?:e[-+]?\d+)?)\s*(?:([pnuµμmkKMG]?)\s*(Ω|\u2126|[Oo]hms?|OHMS?|Hz|[CFVAWH])|([pnuµμmkKMG]?)|(%|℃|°C))")

#: Requirement names (letters and digits only) and the names distributors list them under.
_FIELDS = {
    "voltage": r"drain.{0,4}source voltage|^vdss?\b|collector.*emitter.*voltage|voltage.{0,4}rat|rated voltage|reverse voltage",
    "current": r"continuous drain|^id\b|current.{0,4}rat|rated current|average rectified|output current",
    "rdson": r"rds.{0,3}on|drain.*on.*resistance",
    "qg": r"gate charge|^qg\b",
    "vgsth": r"threshold voltage|vgs.?th",
    "vgs": r"^vgs$|vgs \(max|gate.{0,4}source voltage",
    "ciss": r"ciss|^input capacitance",
    "coss": r"coss|^output capacitance",
    "crss": r"crss|reverse transfer capacitance",
    "power": r"power dissipation|^power",
    "resistance": r"^resistance",
    "dcr": r"dcr|dc resistance",
    "capacitance": r"^capacitance",
    "inductance": r"^inductance",
    "isat": r"saturation",
    "esr": r"esr|equivalent series resistance",
    "tolerance": r"^tolerance",
}
_ALIASES = {"vds": "voltage", "vdss": "voltage", "id": "current", "rds": "rdson", "gatecharge": "qg", "vth": "vgsth"}


def quantity(text) -> tuple[float, str] | None:
    """(value in base units, unit) of "5mΩ", "30 nC", "±1%" or a plain number; None for anything else."""
    if isinstance(text, bool) or text is None:
        return None
    if isinstance(text, (int, float)):
        return float(text), ""
    m = _QUANTITY.fullmatch(str(text).strip())
    if not m:
        return None
    digits = m[2].replace(",", "") if re.fullmatch(r"\d{1,3}(,\d{3})+(\.\d+)?", m[2]) else m[2].replace(",", ".")
    try:
        value = float(digits) * _PREFIX[m[3] or m[5] or ""]
    except ValueError:
        return None
    unit = m[4] or m[6] or ""
    unit = "Ω" if unit == "\u2126" or unit.lower().startswith("ohm") else "℃" if unit == "°C" else unit
    return (-value if m[1] == "-" else value), unit


@dataclass
class Requirement:
    exact: object = None
    low: float | None = None
    high: float | None = None
    unit: str = ""
    at: tuple[float, str] | None = None
    qty: int = 1

    @property
    def is_range(self) -> bool:
        return self.low is not None or self.high is not None

    def __str__(self) -> str:
        if not self.is_range:
            return str(self.exact)
        said = [f"{word} {v:g}{' ' + self.unit if self.unit else ''}"
                for word, v in (("at least", self.low), ("at most", self.high)) if v is not None]
        return " and ".join(said) + (f" at {self.at[0]:g} {self.at[1]}" if self.at else "")


def read_requirements(given: dict) -> dict[str, Requirement]:
    """Requirements as asked: {"min", "max", "at", "qty"} for a range, anything else for an exact value."""
    out = {}
    for name, want in given.items():
        if not isinstance(want, dict):
            out[name] = Requirement(exact=want)
            continue
        if extra := set(want) - {"min", "max", "at", "qty"}:
            raise ToolInputError(f"{name}: unknown key {sorted(extra)[0]!r}.", remedy="A range takes min, max, at and qty (price).")
        bounds = {k: quantity(want[k]) for k in ("min", "max", "at") if want.get(k) is not None}
        if bad := [k for k, v in bounds.items() if v is None]:
            raise ToolInputError(f"{name}: {bad[0]} {want[bad[0]]!r} is not a value.",
                                 remedy='Give a number in base units or a value with its unit, e.g. 0.005 or "5mΩ".')
        low, high = bounds.get("min"), bounds.get("max")
        if low is None and high is None:
            raise ToolInputError(f"{name}: a range needs min or max.")
        if low and high and (low[0] > high[0] or (low[1] and high[1] and low[1] != high[1])):
            raise ToolInputError(f"{name}: min {want['min']!r} and max {want['max']!r} are not a range.")
        out[name] = Requirement(low=low and low[0], high=high and high[0], unit=(high and high[1]) or (low and low[1]) or "",
                                at=bounds.get("at"), qty=int(want.get("qty") or 1))
    return out


def _bare(name: str) -> str:
    return re.sub(r"[\W_]", "", name).lower()


def _listed(part: dict, name: str, qty: int):
    """What the part lists for `name`: one of its own fields, or one of its specs."""
    bare = _bare(name)
    if bare in ("price", "unitprice"):
        return parts.unit_price(part, qty)
    specs = part.get("specs") or {}
    for key, value in (*part.items(), *specs.items()):
        if _bare(key) == bare:
            return value
    pattern = _FIELDS.get(_ALIASES.get(bare, bare))
    return next((v for k, v in specs.items() if pattern and re.search(pattern, k, re.I)), None)


def _near(a: float, b: float) -> bool:
    return abs(a - b) <= 1e-6 * max(abs(a), abs(b))


def _same(listed, exact) -> bool:
    if str(listed).strip().casefold() == str(exact).strip().casefold():
        return True
    a, b = quantity(listed), quantity(exact)
    return bool(a and b and _near(a[0], b[0]) and (a[1] == b[1] or not (a[1] and b[1])))


def _in_range(listed, want: Requirement) -> tuple[bool | None, str]:
    """(met, why it is not known). One value may be listed for several conditions: "1.1mΩ@10V;1.6mΩ@4.5V"."""
    results = []
    for piece in re.split(r"[;、]|,\s*(?=[^,@]*@)", str(listed)):
        text, _, condition = piece.partition("@")
        if want.at:
            stated = [quantity(w) for w in re.split(r"[,\s]+(?=\d)", condition.strip(" ()"))]
            if not any(q and _near(abs(q[0]), abs(want.at[0])) and (not want.at[1] or q[1] == want.at[1]) for q in stated):
                continue
        found = quantity(text)
        if found is None:
            return None, f"{listed!r} cannot be read as one value"
        value, unit = found
        if want.unit and unit and unit != want.unit:
            return None, f"{listed!r} is not in {want.unit}"
        if unit in ("V", "A"):          # P-channel and PNP parts may list negative values
            value = abs(value)
        margin = 1e-9 * abs(value)
        results.append((want.low is None or value >= want.low - margin) and (want.high is None or value <= want.high + margin))
    if not results:
        return None, f"{listed!r} does not state the condition asked for"
    if len(set(results)) > 1:
        return None, f"{listed!r} meets it only under some conditions: say which with `at`"
    return results[0], ""


def judge(part: dict, wanted: dict[str, Requirement]) -> tuple[str, dict]:
    """("match", "differs" or "unknown", {"values", "differs", "unknown"}): one unmet requirement is enough to differ."""
    values, differs, unknown = {}, {}, {}
    for name, want in wanted.items():
        listed = _listed(part, name, want.qty)
        if listed is None or str(listed).strip() in ("", "-"):
            unknown[name] = "not listed"
            continue
        met, why = _in_range(listed, want) if want.is_range else (_same(listed, want.exact), "")
        if met is None:
            unknown[name] = why
        else:
            (values if met else differs)[name] = listed
    verdict = "differs" if differs else "unknown" if unknown else "match"
    return verdict, {"values": values, "differs": differs, "unknown": unknown}
