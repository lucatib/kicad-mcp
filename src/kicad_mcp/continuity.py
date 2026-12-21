"""A continuity table made with a multimeter, read into the board model.

    | Position | Connected to   | Rest voltage | Notes        |
    | J1.1.3   | U1.7           | 2.5 V        | twisted pair |
    | J1.1.1   | GND            | 0            |              |
    | J1.1.5   | NC             |              |              |

Every row is a measurement, so it confirms connections and wins over photo
readings. Nothing is settled silently: conflicts are listed, and so are the
rows that cannot be used.
"""
from __future__ import annotations

import csv
import io
import re
from pathlib import Path

from . import board_model
from .errors import ToolInputError

COLUMNS = {
    "position": {"position", "pin", "point", "from", "posizione", "punto", "da"},
    "target": {"connected to", "connects to", "connection", "to", "collegato a", "connesso a", "collegamento", "a"},
    "voltage": {"rest voltage", "voltage", "voltage at rest", "tensione a riposo", "tensione"},
    "note": {"notes", "note", "comment", "comments", "commenti"},
}
OPEN = {"nc", "n.c.", "none", "nothing", "open", "not connected", "no connection", "nessuno", "niente", "aperto",
        "non collegato"}
UNREAD = {"", "?", "??", "-", "--", "–", "—", "tbd", "n/a"}
_TARGETS = re.compile(r"[,;]|<br\s*/?>|\s+(?:and|e)\s+", re.I)
_SUPPLY_REF = r"(?!V(?:CC|DD|EE|SS|BAT|IN|BUS|OUT|REF))"
_FOREIGN = re.compile(rf"^{_SUPPLY_REF}([A-Za-z]{{1,3}}\d+[A-Za-z]?)[.\-:/ ]\s*(?:pin\s*)?\w", re.I)
_NET = re.compile(r"^[\w+\-./#~]+$")
_ROW_COLUMN = re.compile(r"^(?:R|row|riga)\s*(\d+)[\s.\-:/,]*(?:C|col|column|colonna)\s*(\d+)$", re.I)
_SIZE = re.compile(r"(?<![\d.,])(\d+)\s*[x×]\s*(\d+)(?!\d|[.,]\d)")
_PIN_COUNT = re.compile(r"(?<!\w)(\d+)[\s-]*(?:pin|pins|way|holes?|poli|fori|contatti)(?!\w)", re.I)
_VOLTS = re.compile(r"^[~≈]?\s*([+-]?\d+(?:[.,]\d+)?)\s*(m?)V?$", re.I)


class _Unusable(Exception):
    """A cell that gives no reading; the message says why."""


# --- the table -----------------------------------------------------------------------


def _header(cells: list[str]) -> dict[str, int]:
    out: dict[str, int] = {}
    for i, cell in enumerate(cells):
        name = " ".join(re.sub(r"\(.*?\)|[^a-z ]", " ", cell.lower()).split())
        for column, aliases in COLUMNS.items():
            if name in aliases and column not in out:
                out[column] = i
    return out


def _is_table(header: dict[str, int]) -> bool:
    return "position" in header and "target" in header


def _clean(cell: str) -> str:
    return cell.strip().strip("`*").strip()


def _row(cells: list[str], header: dict[str, int], width: int, heading: str) -> dict | None:
    if not any(c.strip() for c in cells):
        return None
    row = {k: _clean(cells[i]) if i < len(cells) else "" for k, i in header.items()}
    return {"voltage": "", "note": "", **row, "heading": heading,
            "overflow": any(c.strip() for c in cells[width:])}


def _markdown(text: str) -> list[dict]:
    rows: list[dict] = []
    header: dict[str, int] | None = None
    width, heading = 0, ""
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            heading, header = line.lstrip("#").strip(), None
        elif "|" not in line:
            header = None
        else:
            body = line[1:] if line.startswith("|") else line
            body = body[:-1] if body.endswith("|") and not body.endswith("\\|") else body
            cells = [c.replace("\\|", "|") for c in re.split(r"(?<!\\)\|", body)]
            if header is None:
                header, width = _header(cells), len(cells)
            elif _is_table(header) and not all(re.fullmatch(r"\s*:?-+:?\s*", c) for c in cells):
                row = _row(cells, header, width, heading)
                if row:
                    rows.append(row)
            continue
    return rows


def _csv(text: str) -> list[dict]:
    lines = text.splitlines()
    first = next((x for x in lines if x.strip()), "")
    delimiter = max(";\t,", key=lambda d: len(_header(next(csv.reader([first], delimiter=d), []))))
    table = [r for r in csv.reader(io.StringIO(text), delimiter=delimiter) if any(c.strip() for c in r)]
    if not table or not _is_table(_header(table[0])):
        return []
    header = _header(table[0])
    return [r for r in (_row(c, header, len(table[0]), "") for c in table[1:]) if r]


def _read(source: str) -> list[dict]:
    p = Path(source).expanduser()
    kind = p.suffix.lower()
    if kind not in (".md", ".markdown", ".csv", ".tsv", ".txt"):
        raise ToolInputError(f"{p.name} is not a .md or .csv table.",
                             remedy="Export the table as CSV, or write it as a markdown table.")
    if not p.is_file():
        raise ToolInputError(f"No file at {p}.")
    raw = p.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", "replace")
    rows = _markdown(text) if kind in (".md", ".markdown") else _csv(text) or _markdown(text)
    if not rows:
        raise ToolInputError(f"{p.name} holds no table with the columns Position and Connected to, and rows.",
                             remedy="Name the columns so; Rest voltage and Notes are optional.")
    return rows


# --- cells ---------------------------------------------------------------------------


def _endpoint(text: str, refs: set[str]) -> str | None:
    """REF.PIN when `text` starts with a part of the model: U1.7, U1-7, U1 pin 7, J1.1.3."""
    for ref in sorted(refs, key=len, reverse=True):
        if text.upper() == ref.upper():
            raise _Unusable(f"{ref} is a part: say which pin, e.g. {ref}.1")
        if text.upper().startswith(ref.upper()) and text[len(ref)] in ".-:/ ":
            pin = re.sub(r"^[.\-:/ ]+(?:pin\s*)?", "", text[len(ref):], flags=re.I)
            if not pin or re.search(r"\s", pin):
                raise _Unusable(f"{text!r} does not name one pin of {ref}")
            return f"{ref}.{pin}"
    foreign = _FOREIGN.match(text)
    if foreign:
        raise _Unusable(f"no part {foreign.group(1)} in the model: add it with update_board_model")
    return None


def _position(text: str, refs: set[str], connector: str | None) -> str:
    cell = _ROW_COLUMN.match(text)
    if cell:
        text = f"{cell[1]}.{cell[2]}"
    end = _endpoint(text, refs)
    if end:
        return end
    if not connector:
        raise _Unusable("no part named: write e.g. J1.1.3, name the connector in the table's heading, or pass "
                        "`connector`")
    if not text or re.search(r"\s", text):
        raise _Unusable(f"{text!r} is not a position")
    return f"{connector}.{text}"


def _reading(text: str, refs: set[str]) -> tuple[set[str], set[str], bool, list[str]]:
    """(pins, net names, measured open, why the rest of the cell cannot be used)."""
    if text.lower() in OPEN:
        return set(), set(), True, []
    if text.lower() in UNREAD:
        return set(), set(), False, []
    pins, nets, reasons = set(), set(), []
    for item in filter(None, (_clean(t) for t in _TARGETS.split(text))):
        try:
            end = _endpoint(item, refs)
            if end:
                pins.add(end)
            elif re.fullmatch(r"\d+([.,]\d+)?", item):
                raise _Unusable(f"{item!r} may be a pin or a voltage: write e.g. J1.{item} or +{item}V")
            elif item.lower() in OPEN | UNREAD or not _NET.match(item):
                raise _Unusable(f"{item!r} is neither a pin nor a net name")
            else:
                nets.add(item)
        except _Unusable as exc:
            reasons.append(str(exc))
    if len(nets) > 1:
        reasons.append(f"two net names in one row: {', '.join(sorted(nets))}")
        nets = set()
    return pins, nets, False, reasons


def _heading_connector(heading: str, parts: list[dict]) -> str | None:
    """The one part a heading names, or else the one connector of the size it gives: 2x10, or 20 pins."""
    named = [p["ref"] for p in parts if re.search(rf"(?<!\w){re.escape(p['ref'])}(?!\w)", heading, re.I)]
    if named:
        return named[0] if len(named) == 1 else None
    sizes = {p["ref"]: (int(m[1]), int(m[2])) for p in parts
             if re.match(r"(J|P|CN|CON|X)\d", p["ref"], re.I) and (m := _SIZE.search(p.get("package") or ""))}
    size, count = _SIZE.search(heading), _PIN_COUNT.search(heading)
    if size:
        found = [r for r, s in sizes.items() if sorted(s) == sorted((int(size[1]), int(size[2])))]
    elif count:
        found = [r for r, (a, b) in sizes.items() if a * b == int(count[1])]
    else:
        return None
    return found[0] if len(found) == 1 else None


# --- into the model ------------------------------------------------------------------


def _collect(rows: list[dict], parts: list[dict], connector: str | None):
    """Readings by position, plus the conflicts, unusable rows and rows still to measure found on the way."""
    refs = {p["ref"] for p in parts}
    readings: dict[str, dict] = {}
    conflicts, unresolved, not_measured = [], [], []
    owner = {h: _heading_connector(h, parts) for h in {r["heading"] for r in rows}}
    unnamed = [h for h, ref in owner.items() if ref is None]
    for row in rows:
        unread = row["target"].lower() in UNREAD
        if unread and row["voltage"].lower() in UNREAD and not row["note"]:
            not_measured.append(row["position"])
            continue
        def skip(reason: str, row=row) -> None:
            unresolved.append({"position": row["position"], "connected_to": row["target"], "reason": reason})
        try:
            at = _position(row["position"], refs, owner[row["heading"]] or (connector if len(unnamed) == 1 else None))
        except _Unusable as exc:
            skip(str(exc))
            continue
        if row["overflow"]:
            skip("the row has more cells than the header: quote a cell that holds the separator")
            continue
        if unread:
            not_measured.append(row["position"])  # its voltage and note still count
        pins, nets, is_open, reasons = _reading(row["target"], refs)
        if at in pins:
            pins.discard(at)
            reasons.append("the position is connected to itself")
        for reason in reasons:
            skip(reason)
        new = {"pins": pins, "nets": nets, "open": is_open, "texts": [row["target"]],
               "voltages": [row["voltage"]], "notes": [row["note"]], "conflict": False}
        old = readings.get(at)
        if old is None:
            readings[at] = new
            continue
        for k in ("texts", "voltages", "notes"):
            old[k] += new[k]
        measured = [bool(r["pins"] or r["nets"] or r["open"]) for r in (old, new)]
        if all(measured) and any(old[k] != new[k] for k in ("pins", "nets", "open")):
            old["conflict"] = True
        elif measured[1]:
            old.update({k: new[k] for k in ("pins", "nets", "open")})
    for at, r in list(readings.items()):
        if r["conflict"]:
            conflicts.append({"kind": "repeated_position", "position": at, "table": r["texts"],
                              "message": "the table gives this position different targets; neither was applied: "
                                         "measure it again"})
            del readings[at]
    return readings, conflicts, unresolved, not_measured


def _apply(model: dict, readings: dict[str, dict], conflicts: list[dict]) -> int:
    """Write the readings into the model. Returns how many connections they newly confirm."""
    pins = {f"{p['ref']}.{p['pin']}": p for p in model["pins"]}
    links = {board_model._pair(c): c for c in model["connections"]}
    confirmed = 0

    def pin(end: str) -> dict:
        if end not in pins:
            ref, number = board_model._split(end)
            pins[end] = {"ref": ref, "pin": number, "name": "", "net": None}
            model["pins"].append(pins[end])
        return pins[end]

    def note(text: str) -> None:
        if {"text": text} not in model["notes"]:
            model["notes"].append({"text": text})

    def join(a: str, b: str) -> None:
        nonlocal confirmed
        pin(a), pin(b)
        old = links.get(tuple(sorted((a, b))))
        if old is not None and old["status"] == "confirmed":
            return
        new = {"a": a, "b": b, "source": "continuity", "status": "confirmed"}
        if old is None:
            model["connections"].append(new)
        else:
            model["connections"][model["connections"].index(old)] = new
        links[tuple(sorted((a, b)))] = new
        confirmed += 1

    def disagree(at: str, earlier: str, r: dict) -> None:
        conflicts.append({"kind": "measurements_disagree", "position": at, "model": earlier, "table": r["texts"],
                          "message": "an earlier measurement says otherwise and was kept: measure it again, then "
                                     "correct the model with update_board_model"})

    applied: dict[str, dict] = {}
    for at, r in readings.items():
        measured = sorted({e for pair, c in links.items() if c["status"] == "confirmed" and at in pair for e in pair}
                          - {at})
        opened = [e for e in (at, *sorted(r["pins"])) if pins.get(e, {}).get("no_connect")]
        if r["open"] and measured:
            disagree(at, "connected to " + ", ".join(measured), r)
            continue
        if (r["pins"] or r["nets"]) and opened:
            disagree(at, ", ".join(opened) + " measured as not connected", r)
            continue
        applied[at] = r
        if r["open"]:
            pin(at)["no_connect"] = True
        for end in sorted(r["pins"]):
            join(at, end)
        for net in r["nets"]:
            if pin(at).get("net") not in (None, net):
                conflicts.append({"kind": "net_name", "position": at, "model": pins[at]["net"], "table": net,
                                  "message": "the model had another net name here; the table's was used"})
            pin(at)["net"] = net

    # Two positions that reach the same net reach each other.
    shared: dict[str, list[str]] = {}
    for at, r in applied.items():
        for net in r["nets"]:
            shared.setdefault(net, []).append(at)
    for first, *others in shared.values():
        for other in others:
            if not any(first in g and other in g for g in board_model._groups(model, confirmed_only=True)):
                join(first, other)

    for at, r in readings.items():
        for text in dict.fromkeys(t for t in r["voltages"] if t):
            volts = _VOLTS.match(text)
            if volts:
                pin(at)["rest_voltage_v"] = float(volts[1].replace(",", ".")) / (1000 if volts[2] else 1)
            elif text.lower() not in UNREAD:
                note(f"{at}: rest voltage: {text}")
        for text in filter(None, r["notes"]):
            note(f"{at}: {text}")
    _drop_guesses(model, applied, pins, conflicts, note)
    return confirmed


def _drop_guesses(model: dict, applied: dict, pins: dict, conflicts: list[dict], note) -> None:
    """Photo guesses on a measured position that the measurements contradict.

    A row says what the pin reaches, not everything it reaches, so another pin
    on the same net is no contradiction. A pin measured as open is, and so are
    two different net names.
    """
    group = {p: i for i, g in enumerate(board_model._groups(model, confirmed_only=True)) for p in g}
    called: dict[int, set[str]] = {}
    for end, i in group.items():
        if pins.get(end, {}).get("net"):
            called.setdefault(i, set()).add(pins[end]["net"])
    for c in list(model["connections"]):
        if c["status"] == "confirmed":
            continue
        for at, other in ((c["a"], c["b"]), (c["b"], c["a"])):
            r = applied.get(at)
            if r is None or not (r["pins"] or r["nets"] or r["open"]) or group[at] == group[other]:
                continue
            if not r["open"] and len(called.get(group[at], set()) | called.get(group[other], set())) < 2:
                continue
            said = ", ".join(t for t in r["texts"] if t)
            conflicts.append({"kind": "photo_against_tester", "position": at, "photo": other, "table": r["texts"],
                              "message": "the photo guess was dropped: the tester found something else"})
            note(f"{at}: photo guess to {other} (confidence {c.get('confidence')}) dropped, measured: {said}")
            model["connections"].remove(c)
            break


def import_table(source: str, path: str, connector: str | None = None) -> dict:
    """Read the table at `source` into the board model at `path`."""
    rows = _read(source)
    with board_model._LOCK:
        p, model = board_model._open(path)
        refs = {r["ref"] for r in model["parts"]}
        if connector is not None and connector not in refs:
            raise ToolInputError(f"No part {connector!r} in the model.",
                                 remedy="Add the connector with update_board_model first.")
        readings, conflicts, unresolved, not_measured = _collect(rows, model["parts"], connector)
        confirmed = _apply(model, readings, conflicts)
        errors, warnings = board_model.problems(model)
        out = {"saved": not errors, "path": str(p), "rows": len(rows), "conflicts": conflicts,
               "unresolved": unresolved, "not_measured": not_measured, "warnings": warnings}
        if errors:
            return {**out, "errors": errors, "next": "Nothing was written: the measurements contradict each other or "
                                                     "the model. Correct the table or the model, then import again."}
        board_model._save(p, model)
    return {**out, "confirmed_count": confirmed, "counts": board_model._counts(model)}
