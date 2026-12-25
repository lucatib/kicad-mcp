"""Draw placed parts with another library symbol, as KiCad's Change Symbols does.

The part stays the same one: reference, fields, footprint and uuid, so the
board still finds it. Pins pair by number. Where the new symbol has its pins at
the same points, only the drawing changes; otherwise the sheet is laid out
again by `rails`, which wires every pin where it now is.
"""

from __future__ import annotations

import copy
from collections import Counter, defaultdict
from dataclasses import replace
from fnmatch import fnmatchcase
from pathlib import Path

from . import moves as moves_mod
from . import rails, sexpr, tidy, wiring
from .circuit import natural_key
from .editor import SchematicEditor, _bounds, _embedded_definitions, _local_points, _placed_unit, _reference
from .errors import ToolInputError
from .generator import PlacedSymbol, _uuid

# Changed parts wait here, clear of the sheet and of each other, until the layout places them.
PARK, APART = 2540.0, 254.0


def resolve(tree, changes: list[dict]) -> dict[str, str]:
    """reference -> lib_id. References may be globs; the last change that names a part wins."""
    placed = {r for s in sexpr.children(tree, "symbol") if (r := _reference(s)) and not r.startswith("#")}
    out: dict[str, str] = {}
    for change in changes:
        wanted, lib_id = change.get("references"), change.get("lib_id")
        wanted = [wanted] if isinstance(wanted, str) else wanted
        if not wanted or not lib_id:
            raise ToolInputError("A change needs references and a lib_id.",
                                 remedy='Give {"references": ["R*"], "lib_id": "Device:R"}.')
        for pattern in wanted:
            hits = [r for r in placed if fnmatchcase(r, pattern)]
            if not hits:
                raise ToolInputError(f"No part {pattern!r} on this sheet.",
                                     remedy="Check the references with list_schematic_symbols.")
            out.update(dict.fromkeys(hits, lib_id))
    if not out:
        raise ToolInputError("No changes given.", remedy='Give [{"references": ["R*"], "lib_id": "Device:R"}].')
    return out


def _new_pins(index, old: PlacedSymbol, lib_id: str, nets: dict) -> list:
    pins = index.pins(lib_id)
    if any(p.unit > 1 for p in pins) or old.unit > 1:
        raise ToolInputError(f"{old.reference}: parts of several units cannot be changed.",
                             remedy="Use remove_symbols and add_symbol_to_schematic.")
    has = {p.number for p in pins}
    lost = [p.number for p in old.pins if p.number not in has and nets.get((old.reference, p.number))]
    if lost:
        raise ToolInputError(f"{lib_id} has no pin {', '.join(lost)}, which {old.reference} has wired.",
                             remedy="See its pins with get_symbol_pins and choose a symbol numbered like the part.")
    return pins


def same_points(index, tree, wanted: dict[str, str]) -> bool:
    """Whether every new symbol has its pins exactly where the old one has them."""
    embedded = _embedded_definitions(tree)

    def spots(pins):
        return {(p.number, p.x, p.y, p.angle) for p in pins}

    return all(spots(old.pins) == spots(index.pins(wanted[old.reference]))
               for s in sexpr.children(tree, "symbol") if _reference(s) in wanted
               and (old := _placed_unit(index, embedded, s)))


def _faced(new: PlacedSymbol, nets: dict, power_nets) -> PlacedSymbol:
    """Flipped top to bottom when that turns its supply pins up and its ground pins down."""
    want = {"up": -1, "down": 1}
    score = sum(want.get(rails.rail(nets.get((new.reference, p.number)), power_nets), 0) * new.pin_outward(p)[1]
                for p in new.pins)
    if not score:  # between two supplies, the one with most pins is the source
        size = Counter(nets.values())
        score = sum(want.get(rails.rail(net, power_nets), 0) * new.pin_outward(p)[1] * size[net]
                    for p in new.pins if (net := nets.get((new.reference, p.number))))
    return replace(new, mirror="x") if score < 0 else new


def _redefine(editor, index, symbol, lib_id: str, pins) -> None:
    sexpr.child(symbol, "lib_id")[1] = lib_id
    numbers = {p.number for p in pins}
    symbol[:] = [n for n in symbol if not (isinstance(n, list) and n and (
        n[0] == sexpr.sym("lib_name") or (n[0] == sexpr.sym("pin") and str(n[1]) not in numbers)))]
    editor._ensure_lib_symbol(index, lib_id)


def _fields_beside(symbol, definition, new: PlacedSymbol) -> None:
    """The visible fields in a column right of the body, clear of pins that point up and down;
    with pins on the right, the reference above the body and the rest below it."""
    body = _bounds([new.to_canvas(x, y) for x, y in _local_points(definition, 1, include_pins=False)])
    props = rails._fields(symbol)
    ways = {tuple(round(v) for v in new.pin_outward(p)) for p in new.pins}
    if (1, 0) in ways and not ways & {(0, 1), (0, -1)}:
        spots = [(body[0], body[1] - 1.905), *((body[0], body[3] + 1.905 + 2.54 * k) for k in range(len(props)))]
    else:
        y = (body[1] + body[3]) / 2 - 1.27 * (len(props) - 1)
        spots = [(body[2] + 1.27, y + 2.54 * k) for k in range(len(props))]
    for prop, (x, y) in zip(props, spots):
        moves_mod._set_at(prop, (round(x, 4), round(y, 4)), 0)
        effects = sexpr.child(prop, "effects")
        if effects is None:
            effects = sexpr.make("effects", sexpr.make("font", sexpr.make("size", 1.27, 1.27)))
            prop.append(effects)
        effects[:] = [n for n in effects if not (isinstance(n, list) and n and n[0] == sexpr.sym("justify"))]
        effects.append(sexpr.make("justify", sexpr.sym("left")))


def redraw(editor, index, wanted: dict[str, str]) -> None:
    """Change symbols whose pins stay where they are."""
    for symbol in sexpr.children(editor.tree, "symbol"):
        if lib_id := wanted.get(_reference(symbol) or ""):
            _redefine(editor, index, symbol, lib_id, index.pins(lib_id))
    editor._prune_unused_lib_symbols()


def swap(editor, index, geom: tidy.SheetGeometry, wanted: dict[str, str]) -> dict[str, tuple[float, float]]:
    """Change the symbols of a sheet whose wiring is names on pins, each name going with its pin.

    Returns where each part was: until the layout places them they are parked off the sheet.
    """
    tree = editor.tree
    embedded = _embedded_definitions(tree)
    on: dict[tuple, list] = defaultdict(list)
    for kind in ("label", "global_label", "hierarchical_label", "no_connect"):
        for node in sexpr.children(tree, kind):
            on[tidy._key(sexpr.values(node, "at"))].append(node)
    for symbol in sexpr.children(tree, "symbol"):
        if (_reference(symbol) or "").startswith("#"):
            placed = _placed_unit(index, embedded, symbol)
            for pin in placed.pins if placed else []:
                on[tidy._key(placed.pin_point(pin))].append(symbol)
    shared = {tidy._key(p) for (ref, _), (p, _) in geom.pins.items() if ref not in wanted}

    homes = {}
    gone: set[int] = set()
    builder = editor._builder()
    copies = []
    parts = [s for s in sexpr.children(tree, "symbol") if _reference(s) in wanted]
    for k, symbol in enumerate(parts):
        old = _placed_unit(index, embedded, symbol)
        lib_id = wanted[old.reference]
        pins = _new_pins(index, old, lib_id, geom.pin_nets)
        new = _faced(PlacedSymbol(old.reference, "", lib_id, x=PARK + APART * k, y=PARK, angle=0.0, unit=1,
                                  uuid="", pins=pins), geom.pin_nets, geom.power_nets)
        homes[old.reference] = (old.x, old.y)
        _redefine(editor, index, symbol, lib_id, pins)
        moves_mod._set_at(symbol, (new.x, new.y), 0)
        symbol[:] = [n for n in symbol if not (isinstance(n, list) and n and n[0] == sexpr.sym("mirror"))]
        if new.mirror:
            symbol.insert(symbol.index(sexpr.child(symbol, "at")) + 1, sexpr.make("mirror", sexpr.sym(new.mirror)))
        _fields_beside(symbol, _embedded_definitions(tree)[lib_id], new)

        was = {p.number: tidy._key(old.pin_point(p)) for p in old.pins}
        for pin in new.pins:
            p = new.pin_point(pin)
            way = tuple(round(v) for v in new.pin_outward(pin))
            angle, justify = moves_mod.LABEL_SIDE.get(way, (0, ["left", "bottom"]))
            for node in on.get(was.get(pin.number), []):
                if was[pin.number] not in shared:
                    gone.add(id(node))
                if node[0] == sexpr.sym("symbol"):
                    if not (_reference(node) or "").startswith("#PWR"):
                        raise ToolInputError(f"A PWR_FLAG sits on {old.reference}, which change_symbols cannot move.",
                                             remedy="Put the flag on a wire of its net first.")
                    value = next((str(q[2]) for q in sexpr.children(node, "property") if q[1] == "Value"), None)
                    builder.add_power_symbol(index, str(sexpr.value(node, "lib_id")), p, way, value=value,
                                             level_value=True)
                    continue
                twin = copy.deepcopy(node)
                if node[0] == sexpr.sym("no_connect"):
                    moves_mod._set_at(twin, p)
                else:
                    moves_mod._set_at(twin, p, angle)
                    side = sexpr.child(sexpr.child(twin, "effects") or [], "justify")
                    if side is not None:
                        side[1:] = [sexpr.sym(j) for j in (justify if node[0] == sexpr.sym("label") else justify[:1])]
                if uid := sexpr.child(twin, "uuid"):
                    uid[1] = _uuid()
                copies.append(twin)
    tree[:] = [n for n in tree if id(n) not in gone]
    builder._labels += copies
    editor._merge(builder)
    editor._prune_unused_lib_symbols()
    return homes


def change_and_verify(install, index, path, changes: list[dict], dry_run: bool = False) -> dict:
    """Change the symbols, lay the sheet out if pins moved, and prove it (wiring.verify_and_write)."""
    path = Path(path)
    editor = SchematicEditor.load(path)
    wanted = resolve(editor.tree, changes)
    for lib_id in set(wanted.values()):
        index.definition(lib_id)  # an unknown symbol is refused before any work
    by_symbol: dict[str, list[str]] = defaultdict(list)
    for ref in sorted(wanted, key=natural_key):
        by_symbol[wanted[ref]].append(ref)
    if same_points(index, editor.tree, wanted):
        original = path.read_text(encoding="utf-8")
        redraw(editor, index, wanted)
        out = {"changed": dict(by_symbol), "laid_out": False}
        return wiring.verify_and_write(install, path, editor, original, out, dry_run, same_pin_names=False)
    out = rails.layout_and_verify(install, index, path, dry_run,
                                  swap=lambda ed, geom: swap(ed, index, geom, wanted))
    out.pop("moves", None)
    return {"changed": dict(by_symbol), "laid_out": True, **out}
