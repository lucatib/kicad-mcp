"""The board model: what is known of a real, undocumented board, as JSON.

Photos give hypotheses, a multimeter gives facts, and the model keeps them apart:
every connection has a status (confirmed, hypothesis) and a source (photo,
continuity). A photo never confirms a connection, and never replaces a measured one.

A pin is written REF.PIN: U1.7, or J1.1.3 for row 1, column 3 of connector J1
(everything after the first dot is the pin).
"""
from __future__ import annotations

import copy
import json
import math
import threading
from pathlib import Path

from .board_scan import _write_atomic
from .errors import ToolInputError

SCHEMA = 1
STATUSES = ("confirmed", "hypothesis")
SOURCES = ("photo", "continuity")
SHAPE = {
    "board": {"name": "text", "outline_mm": "[width, height] or null", "layers": "copper layers, or null if unknown",
              "scale_mm_per_px": {"front-001.png": "mm per pixel of that photo"}},
    "parts": [{"ref": "designator, no dots, e.g. U1", "package": "e.g. SOIC-8", "position_mm": "[x, y] mm from the board's top-left corner seen from the front, or null",
               "side": "front or back", "rotation": "degrees", "pin1_mm": "[x, y] of pin 1, optional",
               "fitted": "false for pads left empty", "marking_raw": "the marking exactly as read",
               "candidates": [{"mpn": "part number", "description": "text", "confidence": "0 to 1"}],
               "function": "the circuit it belongs to, e.g. CAN or Power, optional",
               "confirmed_mpn": "the part number once certain, else null"}],
    "pins": [{"ref": "U1", "pin": "7", "name": "pin name or empty", "position_mm": "[x, y] of its pad, seen from the front, optional",
              "size_mm": "[width, height] of its pad, optional", "net": "net name, or null if unknown",
              "rest_voltage_v": "volts measured at rest, optional",
              "no_connect": "true once measured as connected to nothing"}],
    "connections": [{"a": "U1.7", "b": "J1.1.3 (connector.row.column)", "source": "photo or continuity",
                     "status": "confirmed or hypothesis (default: by source; a photo cannot confirm)",
                     "confidence": "0 to 1", "evidence": {"photo": "file name", "box": "[x0, y0, x1, y1] pixels"}}],
    "notes": [{"text": "free text", "photo": "file name, optional"}],
}
_FIELDS = {k: set(v if isinstance(v, dict) else v[0]) for k, v in SHAPE.items()}
_LISTS = ("parts", "pins", "connections", "notes")
_LOCK = threading.Lock()


# --- reading and checking ------------------------------------------------------------


def _number(v, low=-math.inf, high=math.inf) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and low <= v <= high


def _numbers(v, count: int) -> bool:
    return isinstance(v, list) and len(v) == count and all(_number(x) for x in v)


def _text(v) -> bool:
    return isinstance(v, str) and bool(v.strip())


def _split(endpoint: str) -> tuple[str, str]:
    ref, _, pin = endpoint.partition(".")
    return ref, pin


def _is_endpoint(v) -> bool:
    return isinstance(v, str) and all(p and p == p.strip() for p in _split(v))


def _pair(c: dict) -> tuple[str, str]:
    return tuple(sorted((c["a"], c["b"])))


def _structure(model) -> list[dict]:
    """Wrong types, values and field names; the other checks need these right."""
    out: list[dict] = []

    def bad(where: str, message: str, kind: str = "bad_value") -> None:
        out.append({"kind": kind, "where": where, "message": message})

    def fields(row, allowed: set, where: str) -> bool:
        if not isinstance(row, dict):
            bad(where, "must be an object")
            return False
        for k in row:
            if k not in allowed:
                bad(where, f"unknown field {k!r}; known: {', '.join(sorted(allowed))}", "unknown_field")
        return True

    def want(ok: bool, where: str, message: str) -> None:
        if not ok:
            bad(where, message)

    if not fields(model, {"schema", *SHAPE}, "model"):
        return out
    want(model.get("schema") == SCHEMA, "schema", f"must be {SCHEMA}")
    board = model.get("board", {})
    if fields(board, _FIELDS["board"], "board"):
        outline, layers, scales = board.get("outline_mm"), board.get("layers"), board.get("scale_mm_per_px", {})
        want(isinstance(board.get("name", ""), str), "board.name", "must be text")
        want(outline is None or (_numbers(outline, 2) and min(outline) > 0), "board.outline_mm",
             "must be [width, height] in mm, or null")
        want(layers is None or (isinstance(layers, int) and not isinstance(layers, bool) and layers >= 1),
             "board.layers", "must be a number of copper layers, or null")
        want(isinstance(scales, dict) and all(_number(v) and v > 0 for v in scales.values()),
             "board.scale_mm_per_px", "must map each photo to its millimetres per pixel")
    for key in _LISTS:
        rows = model.get(key, [])
        if not isinstance(rows, list):
            bad(key, "must be a list")
            continue
        for i, row in enumerate(rows):
            where = f"{key}[{i}]"
            if fields(row, _FIELDS[key], where):
                _ROWS[key](row, where, want, fields)
    return out


def _part(row, where, want, fields) -> None:
    want(_text(row.get("ref")) and "." not in row["ref"], where, "'ref' must be a designator without dots")
    for k in ("package", "marking_raw"):
        want(isinstance(row.get(k, ""), str), where, f"'{k}' must be text")
    want(row.get("function") is None or isinstance(row["function"], str), where, "'function' must be text")
    want(row.get("position_mm") is None or _numbers(row["position_mm"], 2), where, "'position_mm' must be [x, y]")
    want(row.get("rotation") is None or _number(row["rotation"]), where, "'rotation' must be degrees")
    want(row.get("pin1_mm") is None or _numbers(row["pin1_mm"], 2), where, "'pin1_mm' must be [x, y]")
    want(isinstance(row.get("fitted", True), bool), where, "'fitted' must be true or false")
    want(row.get("side") in (None, "front", "back"), where, "'side' must be front or back")
    want(row.get("confirmed_mpn") is None or _text(row["confirmed_mpn"]), where,
         "'confirmed_mpn' must be a part number or null")
    candidates = row.get("candidates", [])
    want(isinstance(candidates, list), where, "'candidates' must be a list")
    for j, c in enumerate(candidates if isinstance(candidates, list) else []):
        at = f"{where}.candidates[{j}]"
        if fields(c, {"mpn", "description", "confidence"}, at):
            want(_text(c.get("mpn")), at, "'mpn' must be a part number")
            want(isinstance(c.get("description", ""), str), at, "'description' must be text")
            want(c.get("confidence") is None or _number(c["confidence"], 0, 1), at, "'confidence' must be 0 to 1")


def _pin(row, where, want, fields) -> None:
    want(_text(row.get("ref")), where, "'ref' must be a designator")
    want(_text(row.get("pin")), where, "'pin' must be the pin's number, as text")
    want(isinstance(row.get("name", ""), str), where, "'name' must be text")
    want(row.get("net") is None or _text(row["net"]), where, "'net' must be a net name or null")
    for k in ("position_mm", "size_mm"):
        want(row.get(k) is None or _numbers(row[k], 2), where, f"'{k}' must be two numbers, in mm")
    want(row.get("rest_voltage_v") is None or _number(row["rest_voltage_v"]), where, "'rest_voltage_v' must be volts")
    want(isinstance(row.get("no_connect", False), bool), where, "'no_connect' must be true or false")


def _connection(row, where, want, fields) -> None:
    for k in ("a", "b"):
        want(_is_endpoint(row.get(k)), where, f"'{k}' must be REF.PIN, e.g. U1.7, or J1.1.3 for a connector's row 1, "
                                              "column 3")
    want(row.get("source") in SOURCES, where, "'source' must be photo or continuity")
    want(row.get("status") in STATUSES, where, "'status' must be confirmed or hypothesis")
    want(row.get("confidence") is None or _number(row["confidence"], 0, 1), where, "'confidence' must be 0 to 1")
    evidence = row.get("evidence")
    if evidence is not None and fields(evidence, {"photo", "box"}, f"{where}.evidence"):
        want(_text(evidence.get("photo")), where, "'evidence' needs the photo's file name")
        want(evidence.get("box") is None or _numbers(evidence["box"], 4), where,
             "the evidence 'box' must be [x0, y0, x1, y1] in pixels")


def _note(row, where, want, fields) -> None:
    want(_text(row.get("text")), where, "'text' must not be empty")
    want(row.get("photo") is None or _text(row["photo"]), where, "'photo' must be a file name")


_ROWS = {"parts": _part, "pins": _pin, "connections": _connection, "notes": _note}


def problems(model) -> tuple[list[dict], list[dict]]:
    """(errors, warnings): errors make the model unusable, warnings deserve a look or a measurement."""
    errors = _structure(model)
    if errors:
        return errors, []
    warnings: list[dict] = []
    refs: set[str] = set()
    for p in model.get("parts", []):
        if p["ref"] in refs:
            errors.append({"kind": "duplicate_ref", "where": p["ref"], "message": "two parts have this designator"})
        refs.add(p["ref"])
    pins: set[str] = set()
    for p in model.get("pins", []):
        key = f"{p['ref']}.{p['pin']}"
        if p["ref"] not in refs:
            errors.append({"kind": "unknown_ref", "where": key, "message": f"no part {p['ref']} in the model"})
        if key in pins:
            errors.append({"kind": "duplicate_pin", "where": key, "message": "the pin is listed twice"})
        pins.add(key)
    pairs: set[tuple[str, str]] = set()
    for c in model.get("connections", []):
        where = f"{c['a']} - {c['b']}"
        for ref in sorted({_split(c["a"])[0], _split(c["b"])[0]} - refs):
            errors.append({"kind": "unknown_ref", "where": where, "message": f"no part {ref} in the model"})
        if c["a"] == c["b"]:
            errors.append({"kind": "self_connection", "where": where, "message": "a pin is connected to itself"})
        if _pair(c) in pairs:
            errors.append({"kind": "duplicate_connection", "where": where, "message": "the two pins are joined twice"})
        pairs.add(_pair(c))
        if c["source"] == "photo" and c["status"] == "confirmed":
            errors.append({"kind": "photo_cannot_confirm", "where": where,
                           "message": "a photo gives a hypothesis; confirm it with a continuity measurement"})
    if errors:
        return errors, warnings

    for p in model.get("pins", []):
        key = f"{p['ref']}.{p['pin']}"
        joined = [c for c in model.get("connections", []) if p.get("no_connect") and key in (c["a"], c["b"])]
        if joined:
            measured = any(c["status"] == "confirmed" for c in joined)
            (errors if measured else warnings).append(
                {"kind": "open_pin_connected", "where": key,
                 "message": "the pin was measured as connected to nothing, yet a "
                            + ("measurement" if measured else "hypothesis") + " connects it"})
    names = {f"{p['ref']}.{p['pin']}": p["net"] for p in model.get("pins", []) if p.get("net")}
    reported = []
    for group in _groups(model, confirmed_only=True):
        found = sorted({names[p] for p in group if p in names})
        if len(found) > 1:
            reported.append(found)
            errors.append({"kind": "net_conflict", "where": ", ".join(group), "nets": found,
                           "message": "measurements join pins that carry different net names"})
    groups = _groups(model)
    for group in groups:
        found = sorted({names[p] for p in group if p in names})
        if len(found) > 1 and found not in reported:
            warnings.append({"kind": "net_conflict", "where": ", ".join(group), "nets": found,
                             "message": "a hypothesis joins pins that carry different net names: measure it"})
    for net in sorted(set(names.values())):
        islands = [g for g in groups if any(names.get(p) == net for p in g)]
        if len(islands) > 1:
            warnings.append({"kind": "net_without_connection", "where": net,
                             "message": f"{len(islands)} groups of pins carry this name and no connection joins them: "
                                        + "; ".join(", ".join(g) for g in islands)})
    layers = model.get("board", {}).get("layers")
    if layers and layers > 2:
        warnings.append({"kind": "hidden_layers", "where": "board.layers",
                         "message": f"{layers} layers: photos cannot show the inner ones, so confirm every "
                                    "connection by measurement"})
    return errors, warnings


# --- nets ----------------------------------------------------------------------------


def _groups(model, confirmed_only: bool = False) -> list[list[str]]:
    """Pins joined by connections, as sorted groups; a pin joined to nothing is a group of its own."""
    parent: dict[str, str] = {f"{p['ref']}.{p['pin']}": f"{p['ref']}.{p['pin']}" for p in model.get("pins", [])}

    def find(p: str) -> str:
        parent.setdefault(p, p)
        while parent[p] != p:
            parent[p] = parent[parent[p]]
            p = parent[p]
        return p

    for c in model.get("connections", []):
        a, b = find(c["a"]), find(c["b"])
        if not confirmed_only or c["status"] == "confirmed":
            parent[a] = b
    groups: dict[str, list[str]] = {}
    for p in list(parent):
        groups.setdefault(find(p), []).append(p)
    return sorted(sorted(g) for g in groups.values())


def nets(model) -> list[dict]:
    """The nets the connections make. One is confirmed when measurements alone join all its pins."""
    names = {f"{p['ref']}.{p['pin']}": p["net"] for p in model.get("pins", []) if p.get("net")}
    measured = {tuple(g) for g in _groups(model, confirmed_only=True)}
    out = []
    for group in _groups(model):
        if len(group) < 2:
            continue
        found = sorted({names[p] for p in group if p in names})
        net = {"name": found[0] if len(found) == 1 else None, "pins": group,
               "status": "confirmed" if tuple(group) in measured else "hypothesis"}
        if len(found) > 1:
            net["conflicting_names"] = found
        out.append(net)
    return out


def _counts(model) -> dict:
    connections = model.get("connections", [])
    confirmed = sum(c["status"] == "confirmed" for c in connections)
    return {"parts": len(model.get("parts", [])),
            "unconfirmed_parts": sum(not p.get("confirmed_mpn") for p in model.get("parts", [])),
            "pins": len(model.get("pins", [])), "connections": len(connections),
            "confirmed": confirmed, "hypotheses": len(connections) - confirmed}


# --- the file ------------------------------------------------------------------------


def _file(path: str) -> Path:
    p = Path(path).expanduser().resolve()
    if p.suffix.lower() != ".json":
        raise ToolInputError(f"{p.name} is not a .json file.", remedy="Name the model e.g. board_model.json.")
    return p


def _read(p: Path) -> dict:
    try:
        model = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ToolInputError(f"{p.name} is not valid JSON: {exc}") from exc
    if not isinstance(model, dict) or "schema" not in model or "connections" not in model:
        raise ToolInputError(f"{p.name} is not a board model.", remedy="Pass a file update_board_model wrote, "
                                                                      "or a new file name.")
    return model


def _open(path: str) -> tuple[Path, dict]:
    """An existing model, sound enough to change."""
    p = _file(path)
    if not p.is_file():
        raise ToolInputError(f"No board model at {p}.", remedy="Create it with update_board_model.")
    model = _read(p)
    broken = _structure(model)
    if broken:
        raise ToolInputError(f"{p.name} has errors, so it cannot be updated: "
                             + "; ".join(f"{e['where']} {e['message']}" for e in broken[:5]),
                             remedy="Fix the file by hand, or start a new model.")
    for k in _LISTS:
        model.setdefault(k, [])
    return p, model


def _save(p: Path, model: dict) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    _write_atomic(p, (json.dumps(model, indent=2, ensure_ascii=False, allow_nan=False) + "\n").encode("utf-8"))


def check_file(path: str) -> dict:
    """The model's problems, nets, and the hypotheses to measure, least certain first."""
    p = _file(path)
    if not p.is_file():
        raise ToolInputError(f"No board model at {p}.", remedy="Create it with update_board_model.")
    model = _read(p)
    errors, warnings = problems(model)
    out = {"path": str(p), "valid": not errors, "errors": errors, "warnings": warnings}
    if not _structure(model):
        guesses = [c for c in model["connections"] if c["status"] == "hypothesis"]
        out.update(counts=_counts(model), nets=nets(model),
                   to_measure=sorted(guesses, key=lambda c: c.get("confidence") or 0),
                   unconfirmed_parts=[r["ref"] for r in model.get("parts", []) if not r.get("confirmed_mpn")])
    return out


def update(path: str, changes: dict | None = None, remove: list[str] | None = None) -> dict:
    """Merge `changes` into the model at `path` (made when missing). Nothing is written if the result has errors."""
    p = _file(path)
    with _LOCK:
        new = not p.is_file()
        model = {"schema": SCHEMA, "board": {}, **{k: [] for k in _LISTS}} if new else _open(path)[1]
        removed = _remove(model, remove or [])
        changes = _normal(copy.deepcopy(changes if changes is not None else {}))
        errors = _structure({"schema": SCHEMA, **changes} if isinstance(changes, dict) else changes)
        warnings: list[dict] = []
        kept: list[list[str]] = []
        if not errors:
            kept = _merge(model, changes)
            errors, warnings = problems(model)
        if errors:
            return {"saved": False, "path": str(p), "errors": errors, "warnings": warnings, "shape": SHAPE}
        _save(p, model)
    out = {"saved": True, "path": str(p), "created": new, "counts": _counts(model), "warnings": warnings}
    if remove:
        out["removed"] = removed
    if kept:
        out["kept_measured"] = kept
    return out


def _normal(changes):
    """Pin numbers as text, and a connection's status from its source when none is given."""
    if not isinstance(changes, dict):
        return changes
    rows = {k: [r for r in changes[k] if isinstance(r, dict)] if isinstance(changes.get(k), list) else []
            for k in _LISTS}
    for r in rows["pins"]:
        if isinstance(r.get("pin"), int) and not isinstance(r["pin"], bool):
            r["pin"] = str(r["pin"])
    for r in rows["connections"]:
        r.setdefault("status", "confirmed" if r.get("source") == "continuity" else "hypothesis")
    return changes


def _merge(model: dict, changes: dict) -> list[list[str]]:
    """Fields given replace those there. Returns the measured connections a photo reading left as they were."""
    board = model.setdefault("board", {})
    given = dict(changes.get("board", {}))
    if "scale_mm_per_px" in given:
        given["scale_mm_per_px"] = {**board.get("scale_mm_per_px", {}), **given["scale_mm_per_px"]}
    board.update(given)

    parts = {r["ref"]: r for r in model["parts"]}
    for r in changes.get("parts", []):
        if r["ref"] in parts:
            parts[r["ref"]].update(r)
        else:
            parts[r["ref"]] = r
            model["parts"].append(r)

    pins = {(r["ref"], r["pin"]): r for r in model["pins"]}

    def pin(row: dict) -> None:
        key = (row["ref"], row["pin"])
        if key not in pins:
            pins[key] = {"ref": key[0], "pin": key[1], "name": "", "net": None}
            model["pins"].append(pins[key])
        pins[key].update(row)

    for r in changes.get("pins", []):
        pin(r)

    kept = []
    at = {_pair(c): i for i, c in enumerate(model["connections"])}
    for c in changes.get("connections", []):
        for end in (c["a"], c["b"]):
            ref, number = _split(end)
            pin({"ref": ref, "pin": number})
        i = at.get(_pair(c))
        if i is None:
            at[_pair(c)] = len(model["connections"])
            model["connections"].append(c)
        elif c["source"] == "photo" and model["connections"][i]["source"] == "continuity":
            kept.append([c["a"], c["b"]])
        else:
            model["connections"][i] = c
    model["notes"] += [n for n in changes.get("notes", []) if n not in model["notes"]]
    return kept


def _remove(model: dict, names: list[str]) -> dict:
    """Drop parts ("U2"), pins ("U2.5") with what hangs on them, or connections ("U1.7 - J1.1.3")."""
    before = {k: len(model[k]) for k in ("parts", "pins", "connections")}
    for name in names:
        size = sum(len(model[k]) for k in before)
        ends = [e.strip() for e in str(name).split(" - ")]
        if len(ends) == 2:
            model["connections"] = [c for c in model["connections"] if _pair(c) != tuple(sorted(ends))]
        else:
            ref, number = _split(ends[0])

            def hit(r: str, n: str, ref=ref, number=number) -> bool:
                return r == ref and (not number or n == number)
            if not number:
                model["parts"] = [r for r in model["parts"] if r["ref"] != ref]
            model["pins"] = [r for r in model["pins"] if not hit(r["ref"], r["pin"])]
            model["connections"] = [c for c in model["connections"]
                                    if not hit(*_split(c["a"])) and not hit(*_split(c["b"]))]
        if sum(len(model[k]) for k in before) == size:
            raise ToolInputError(f"Nothing called {name!r} to remove; the model was not changed.",
                                 remedy='Give a part ("U2"), a pin ("U2.5") or a connection ("U1.7 - J1.1.3").')
    return {k: n - len(model[k]) for k, n in before.items()}
