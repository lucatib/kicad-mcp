"""Replace label-connected signal nets with drawn wires.

This is the last step of a session: placement, labelling and ERC are done, so
the sheet is finished and correct. Everything here is arranged so that it can
only leave the sheet as good as it was:

- Which pins form a net comes from kicad-cli's netlist, not our geometry.
- Only nets with local labels are touched; power, global and hierarchical
  nets are left alone.
- A net connected purely by labels -- each on a pin or at the end of one stub
  wire from a pin -- is wired pin to pin and keeps one new label.
- A net that is partly drawn already keeps its drawing and one of its labels
  that sits on a wire. The other labels go, with any wire left dangling
  without them, and the groups of wiring and loose pins that are left are
  joined by new wires, with junctions where they meet the old ones.
- A net is rewired all or nothing, and keeps one label so its name (and
  every netlist reference to it) survives.

`route_and_verify` then proves it with kicad-cli before writing a byte.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from pathlib import Path

from . import cli as kcli
from . import sexpr, tidy, tidy_view, verify
from .editor import SchematicEditor, _bounds, _symbol_pins, _local_points, _on_segment, _text_box, _wire_ends
from .errors import ToolInputError
from .generator import GRID, PlacedSymbol
from .router import Cell, Dir, Grid, route_islands, route_tree, segments
from .symbols import SymbolIndex

Point = tuple[float, float]

TEXT_WIDTH = 1.2  # of a character of 1.27 mm text


@dataclass
class _Net:
    name: str
    pins: dict[tuple[float, float], tuple[Point, Dir]] = field(default_factory=dict)
    labels: list = field(default_factory=list)  # labels to remove
    stubs: list = field(default_factory=list)   # wires to remove
    # Partly drawn nets only:
    wires: list = field(default_factory=list)   # drawn wires that stay
    keep: list | None = None                    # the label that stays
    islands: list = field(default_factory=list)  # groups of `wires`


def route_nets(
    editor: SchematicEditor,
    index: SymbolIndex,
    netlist: dict,
    nets: list[str] | None = None,
    max_length: float | None = None,
    bend_cost: int = 5,
    blocks: bool = False,
) -> dict:
    """Rewire label-connected signal nets in `editor.tree`; see the module doc.

    With `blocks`, only pins in one frame, or without frames near each other, are
    wired together; the net keeps its name on each of those wires and on other pins.

    `netlist` is `cli.parse_kicadxml_netlist` output for the file as loaded.
    """
    result: dict[str, list] = {"routed": [], "unrouted": [], "skipped": []}
    by_text: dict[str, list] = {}
    for label in sexpr.children(editor.tree, "label"):
        by_text.setdefault(str(label[1]), []).append(label)
    wanted = set(nets) if nets else None
    for name in sorted((wanted or set()) - set(by_text)):
        result["skipped"].append({"net": name, "reason": "no local label with this name on the sheet"})

    nodes_by_net = {n["name"]: n["nodes"] for n in netlist["nets"]}
    pins = _pin_table(editor, index)

    candidates = []
    for text in sorted(by_text):
        if wanted is not None and text not in wanted:
            continue
        nodes = nodes_by_net.get(f"/{text}")
        if nodes is None:
            result["skipped"].append({
                "net": text,
                "reason": "power, global or hierarchical net -- kept as symbols/labels",
            })
            continue
        net, reason = _collect(editor, text, by_text[text], nodes, pins)
        if reason == _HAND:
            net, reason = _collect_drawn(editor, text, by_text[text], _pins_of(nodes, pins))
        if reason:
            result["skipped"].append({"net": text, "reason": reason})
            continue
        candidates.append(net)

    if blocks:
        whole, candidates = candidates, []
        for net in whole:
            if net.wires:
                result["skipped"].append({"net": net.name, "reason": "already drawn in part; left as drawn"})
            elif parts := _split(editor, net, max_length):
                candidates += parts
            else:
                result["skipped"].append({"net": net.name, "reason": "no two of its pins are in one block"})

    # Fewest pins first: short, simple nets claim the direct paths, and the
    # big ones -- which can detour -- route around them.
    for net in sorted(candidates, key=lambda n: (len(n.pins), n.name)):
        if net.wires:
            _route_drawn(editor, index, net, max_length, bend_cost, result)
        else:
            route_labelled(editor, index, net, max_length, bend_cost, result)
    return result


NEARBY = 50.8  # mm between pins drawn as neighbours on a sheet without frames


def _split(editor, net: _Net, max_length: float | None) -> list[_Net]:
    """The net cut into what each block holds of it, where that is two pins or more."""
    from .rails import _frame_of, frames  # noqa: PLC0415 - it builds on this module

    found = frames(editor.tree)
    groups: list[list] = []
    for key in net.pins:
        frame = _frame_of(key, found)
        near = [g for g in groups if any(
            frame == _frame_of(k, found) if frame is not None or _frame_of(k, found) is not None
            else abs(k[0] - key[0]) + abs(k[1] - key[1]) <= (max_length or NEARBY) for k in g)]
        groups = [g for g in groups if all(g is not n for n in near)] + [[key, *(k for g in near for k in g)]]
    out = []
    for group in groups:
        if len(group) < 2:
            continue
        stubs = [w for w in net.stubs if any(_key(e) in group for e in _wire_ends(w))]
        ends = {_key(e) for w in stubs for e in _wire_ends(w)} | set(group)
        out.append(_Net(net.name, pins={k: net.pins[k] for k in group}, stubs=stubs,
                        labels=[lab for lab in net.labels if _key(_at(lab)) in ends]))
    return out


def route_labelled(editor, index, net: _Net, max_length, bend_cost, result) -> None:
    """Wire `net.pins`, joined so far by `net.labels`, as one tree with the name on it."""
    grid = _grid(editor, index, net)
    cells = {_cell(p): d for p, d in net.pins.values()}
    edges = route_tree(grid, list(cells), cells, bend_cost)
    if edges is None:
        result["unrouted"].append({
            "net": net.name, "reason": "no clear path between its pins; labels kept",
        })
        return
    runs, junctions = segments(edges)
    length = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in runs) * GRID
    if max_length is not None and length > max_length:
        result["unrouted"].append({
            "net": net.name,
            "reason": f"route would be {length:.1f} mm, over max_length {max_length:g}; labels kept",
        })
        return
    spot = _label_spot(runs, junctions, grid, set(cells), net.name)
    if spot is None:
        result["unrouted"].append({
            "net": net.name, "reason": "no free spot on the new wire for its name label; labels kept",
        })
        return
    _apply(editor, net, runs, junctions, spot)
    result["routed"].append({
        "net": net.name, "pins": len(cells), "wires": len(runs),
        "junctions": len(junctions), "length_mm": round(length, 2),
    })


def _route_drawn(editor, index, net: _Net, max_length, bend_cost, result) -> None:
    """Join a partly drawn net's wiring and loose pins; its drawing stays."""
    grid = _grid(editor, index, net)
    goals, avoid, arms = _island_cells(editor, net, grid)
    loose = {_cell(p): d for key, (p, d) in net.pins.items() if not any(key in i["pins"] for i in net.islands)}
    if any(not g for g in goals):
        result["unrouted"].append({
            "net": net.name, "reason": "part of its drawn wiring has no free point to join; labels kept",
        })
        return
    edges = route_islands(grid, goals, list(loose), loose, avoid, bend_cost)
    if edges is None:
        result["unrouted"].append({
            "net": net.name, "reason": "no clear path between its wiring and pins; labels kept",
        })
        return
    runs, _ = segments(edges) if edges else ([], [])
    length = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in runs) * GRID
    if max_length is not None and length > max_length:
        result["unrouted"].append({
            "net": net.name,
            "reason": f"route would be {length:.1f} mm, over max_length {max_length:g}; labels kept",
        })
        return
    degree: dict[Cell, int] = dict(arms)
    for e in edges:
        for c in e:
            degree[c] = degree.get(c, 0) + 1
    existing = {_cell(_at(j)) for j in sexpr.children(editor.tree, "junction")}
    touched = {c for e in edges for c in e}
    junctions = sorted(c for c in touched if degree[c] >= 3 and c not in existing)
    _apply(editor, net, runs, junctions, None)
    result["routed"].append({
        "net": net.name, "pins": len(net.pins), "wires": len(runs),
        "junctions": len(junctions), "length_mm": round(length, 2),
        "kept_wiring": len(net.wires), "removed_labels": len(net.labels),
    })


def route_and_verify(
    install,
    index: SymbolIndex,
    path: str | Path,
    nets: list[str] | None = None,
    max_length: float | None = None,
    dry_run: bool = False,
    blocks: bool = False,
) -> dict:
    """Route, then prove the result with kicad-cli before touching the file."""
    path = Path(path)
    editor = SchematicEditor.load(path)
    original = path.read_text(encoding="utf-8")
    project = begin_checks(install, path, original)
    net_before = _netlist_of_text(install, original)
    result = route_nets(editor, index, net_before, nets=nets, max_length=max_length, blocks=blocks)
    result["schematic"] = str(path)
    result["written"] = False
    if not result["routed"]:
        result["message"] = "Nothing was routed; the file is unchanged."
        return result
    return verify_and_write(install, path, editor, original, result, dry_run, project)


def begin_checks(install, path: Path, original_text: str) -> verify.Project:
    """Start the 'before' side of the kicad-cli check now, while the edit is worked out."""
    project = verify.Project(path)
    verify.start(install, project, original_text)
    return project


def verify_and_write(install, path: Path, editor: SchematicEditor, original_text: str,
                     result: dict, dry_run: bool, project: verify.Project | None = None,
                     same_pin_names: bool = True, renamed: dict[str, str] | None = None) -> dict:
    """Prove an edited sheet with kicad-cli, then write it -- or write nothing.

    Both versions are checked the same way, on the whole project the sheet
    belongs to (verify.Project): the netlist must be identical and ERC must
    report no more violations. Only then -- and never with `dry_run` -- is
    the original replaced, and only if nobody changed it on disk meanwhile.
    KiCad names a net without a label after a pin of it: with `same_pin_names`
    False, for an edit that gives pins other names, such nets compare by their pins.
    `renamed` maps the names the edit changes on purpose, local name to new net name.
    """
    path = Path(path)
    result.setdefault("schematic", str(path))
    result["written"] = False
    project = project or verify.Project(path)
    before = verify.start(install, project, original_text)
    after = verify.start(install, project, sexpr.dumps(editor.tree))
    net_before, net_after = before[0].result(), after[0].result()
    erc = {"before": before[1].result(), "after": after[1].result()}
    result["erc_violations"] = erc

    if renamed:
        kept = {n["name"] for n in net_after["nets"]}
        net_before = {**net_before, "nets": [
            n if n["name"] in kept else {**n, "name": renamed.get(n["name"].rsplit("/", 1)[-1], n["name"])}
            for n in net_before["nets"]]}
    changed = _connectivity_diff(net_before, net_after, same_pin_names)
    if changed:
        result["verification"] = "failed: connectivity would change"
        result["changed_nets"] = changed[:20]
        result["message"] = "The edit was discarded; the file is unchanged."
        return result
    if erc["after"] > erc["before"]:
        result["verification"] = "failed: ERC violations would increase"
        result["message"] = "The edit was discarded; the file is unchanged."
        return result

    result["verification"] = "passed: identical netlist, no new ERC violations"
    if dry_run:
        result["message"] = "Dry run: verified but not written."
        return result
    if path.read_text(encoding="utf-8") != original_text:
        raise ToolInputError(
            f"{path.name} changed on disk while working; nothing was written.",
            remedy="Save or close it in KiCad, then run the tool again.",
        )
    editor.save()
    result["written"] = True
    return result


def _netlist_of_text(install, text: str) -> dict:
    """The sheet's own netlist, on its own: the local view the geometry works from."""
    return verify.sheet_netlist(install, text, "before.kicad_sch")


# --- redrawing nets that are already drawn ------------------------------


def redraw_nets(editor: SchematicEditor, index: SymbolIndex, netlist: dict, nets: list[str],
                bend_cost: int = 5) -> dict:
    """Take each named net's drawn wiring away and route it afresh as one tree.

    Pins, power symbols and global/hierarchical labels stay; the net's
    local labels go and one comes back on the new wire, as route_nets does.
    A PWR_FLAG on the wiring is an end of the new tree, like a pin. Power
    nets and nets not wholly on this sheet are skipped, and so is a net whose
    new tree would cross more wires, be longer, or be no better at all: it
    stays as drawn, reported "unchanged" with both measures.
    """
    result: dict[str, list] = {"routed": [], "unrouted": [], "skipped": []}
    geom = tidy.SheetGeometry.load(editor, index, netlist)
    nodes_by_net = {n["name"]: n["nodes"] for n in netlist["nets"]}
    for asked in nets:
        name = next((n for n in (asked, f"/{asked.lstrip('/')}") if n in nodes_by_net), None)
        if name is None:
            result["skipped"].append({"net": asked, "reason": "no net of this name on the sheet"})
            continue
        if name in geom.power_nets:
            result["skipped"].append({"net": asked, "reason": "power net: drawn with power symbols, not redrawn"})
            continue
        pins = {}
        missing = None
        for node in nodes_by_net[name]:
            info = geom.pins.get((node["reference"], node["pin"]))
            if info is None:
                missing = f"pin {node['reference']}:{node['pin']} is not drawn on this sheet"
                break
            pins.setdefault(info[0], info)
        if missing:
            result["skipped"].append({"net": asked, "reason": missing})
            continue
        wires = [w for w in geom.wires if w.net == name]
        junctions = [j for j in sexpr.children(editor.tree, "junction")
                     if any(w.touches(tidy._key(_at(j))) for w in wires)]
        local = [lab.node for lab in geom.labels if lab.kind == "label" and geom.net_at(lab.at) == name]
        named = [lab for lab in geom.labels if lab.kind != "label" and geom.net_at(lab.at) == name]
        for lab in named:  # a global or hierarchical label is a fixed end of the tree
            angle = float((sexpr.values(lab.node, "at") + [0, 0, 0])[2])
            exit_dir = {0: (-1, 0), 180: (1, 0), 90: (0, 1), 270: (0, -1)}.get(int(angle) % 360, (-1, 0))
            pins.setdefault(lab.at, (lab.at, exit_dir))
        # A PWR_FLAG (or other "#" symbol) on the net's wiring is not in the
        # netlist, but its wire goes with the net's: it is an end of the tree too.
        for point, exit_dir in geom.flag_pins.items():
            if any(w.touches(point) for w in wires):
                pins.setdefault(point, (point, exit_dir))
        text = name.lstrip("/")
        net = _Net(text, pins={_key(p): (p, d) for p, d in pins.values()}, labels=local,
                   stubs=[w.node for w in wires] + junctions)
        if any(_cell(p) is None for p, _ in net.pins.values()):
            result["skipped"].append({"net": asked, "reason": "a pin is off the 1.27 mm grid"})
            continue
        grid = _grid(editor, index, net)
        cells = {_cell(p): d for p, d in net.pins.values()}
        best = _best_tree(grid, cells, bend_cost)
        if best is None:
            result["unrouted"].append({"net": asked, "reason": "no clear path between its pins; left as drawn"})
            continue
        (cross, length, _), runs, joints = best
        old_cross, old_length = _drawn_crossings(grid, wires), sum(w.length for w in wires)
        if cross > old_cross or length > old_length + 0.01 or (
                cross == old_cross and length > old_length - 0.01):
            result["skipped"].append({
                "net": asked,
                "reason": (f"unchanged: drawn again it would be {length:.2f} mm with {cross} crossing(s), "
                           f"against {old_length:.2f} mm with {old_cross} now; left as drawn"),
            })
            continue
        spot = None
        if not named and local:
            spot = _label_spot(runs, joints, grid, set(cells), net.name)
            if spot is None:
                result["unrouted"].append({"net": asked, "reason": "no free spot for its name label; left as drawn"})
                continue
        _apply(editor, net, runs, joints, spot)
        result["routed"].append({"net": asked, "pins": len(cells), "wires": len(runs),
                                 "junctions": len(joints), "length_mm": round(length, 2),
                                 "was_mm": round(old_length, 2), "crossings": cross,
                                 "was_crossings": old_cross, "removed_wires": len(wires)})
    return result


def _best_tree(grid: Grid, cells: dict[Cell, Dir], bend_cost: int, tries: int = 8):
    """route_tree grown from several pins, the best kept: fewest crossings, then shortest.

    The tree grows greedily from its first pin, so which pin that is decides
    where the trunk runs; one start can cross a wire another goes round.
    Returns ((crossings, length mm, runs), runs, junctions), or None.
    """
    pins = list(cells)
    best = None
    for k in range(min(tries, len(pins))):
        edges = route_tree(grid, pins[k:] + pins[:k], cells, bend_cost)
        if edges is None:
            continue
        runs, joints = segments(edges)
        on = {c for e in edges for c in e}
        cross = sum(1 for c in on if c in grid.horizontal or c in grid.vertical)
        length = sum(abs(a[0] - b[0]) + abs(a[1] - b[1]) for a, b in runs) * GRID
        score = (cross, round(length, 2), len(runs))
        if best is None or score < best[0]:
            best = (score, runs, joints)
    return best


def _drawn_crossings(grid: Grid, wires) -> int:
    """How many other nets' wires the net's drawing crosses now (`grid` holds them, not it)."""
    count = 0
    for w in wires:
        a, b = _cell(w.a), _cell(w.b)
        if a is None or b is None or not w.orthogonal:
            continue
        across = grid.vertical if w.horizontal else grid.horizontal
        step = ((b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1]))
        span = abs(a[0] - b[0]) + abs(a[1] - b[1])
        count += sum(1 for k in range(1, span) if (a[0] + step[0] * k, a[1] + step[1] * k) in across)
    return count


def redraw_and_verify(install, index: SymbolIndex, path: str | Path, nets: list[str],
                      dry_run: bool = False, pictures: bool = False) -> dict:
    """redraw_nets on the file, proved by verify_and_write, with audit totals before and after.

    With `pictures`, result["pictures"] holds PNG bytes (before, after) of
    the area the redrawn nets cover.
    """
    path = Path(path)
    editor = SchematicEditor.load(path)
    original = path.read_text(encoding="utf-8")
    project = begin_checks(install, path, original)
    net_before = _netlist_of_text(install, original)
    geom_before = tidy.SheetGeometry.load(editor, index, net_before)
    result = redraw_nets(editor, index, net_before, nets)
    result["schematic"] = str(path)
    result["written"] = False
    result["audit_before"] = tidy.audit(geom_before)["totals"]
    if not result["routed"]:
        result["message"] = "Nothing was redrawn; the file is unchanged."
        return result
    geom_after = tidy.SheetGeometry.load(editor, index, net_before)
    result["audit_after"] = tidy.audit(geom_after)["totals"]
    if pictures:
        names = {geom_before.net_at(p) for p, _ in geom_before.pins.values()}
        wanted = {n for n in names if n and n.lstrip("/") in {r["net"].lstrip("/") for r in result["routed"]}}
        result["pictures"] = tidy_view.before_after(
            (SchematicEditor.load(path), geom_before), (editor, geom_after), index, wanted)
    return verify_and_write(install, path, editor, original, result, dry_run, project)


# --- which nets, which pins ----------------------------------------------


def _pin_table(editor: SchematicEditor, index: SymbolIndex) -> dict[str, dict[str, tuple[Point, Dir]]]:
    """reference -> pin number -> (canvas connection point, outward direction)."""
    table: dict[str, dict[str, tuple[Point, Dir]]] = {}
    for ref in editor.references():
        try:
            units = editor.placements(index, ref)
        except ToolInputError:
            continue  # library gone: its pins can't be routed to, nor its nets
        for sym in units:
            for pin in sym.pins:
                dx, dy = sym.pin_outward(pin)
                table.setdefault(ref, {})[pin.number] = (sym.pin_point(pin), (round(dx), round(dy)))
    return table


_HAND = "connected by hand-drawn wiring as well as labels; left as drawn"


def _pins_of(nodes, pins) -> dict:
    found = {}
    for node in nodes:
        info = pins[node["reference"]][node["pin"]]
        found.setdefault(_key(info[0]), info)
    return found


def _collect(editor, text, labels, nodes, pins) -> tuple[_Net | None, str | None]:
    net = _Net(text, labels=list(labels))
    for node in nodes:
        info = pins.get(node["reference"], {}).get(node["pin"])
        if info is None:
            return None, f"pin {node['reference']}:{node['pin']} is not drawn on this sheet"
        if _cell(info[0]) is None:
            return None, f"pin {node['reference']}:{node['pin']} is off the 1.27 mm grid"
        net.pins.setdefault(_key(info[0]), info)
    if len(net.pins) < 2:
        return None, "fewer than two pins: nothing to wire"

    ends: dict[tuple[float, float], list] = {}
    for wire in sexpr.children(editor.tree, "wire"):
        for end in _wire_ends(wire):
            ends.setdefault(_key(end), []).append(wire)
    hand = _HAND

    reached: set[tuple[float, float]] = set()
    for label in labels:
        at = _key(_at(label))
        if at in net.pins:
            reached.add(at)
            continue
        wires = ends.get(at, [])
        if len(wires) != 1:
            return None, hand
        far = [e for e in _wire_ends(wires[0]) if _key(e) != at]
        if len(far) != 1 or _key(far[0]) not in net.pins:
            return None, hand
        net.stubs.append(wires[0])
        reached.add(_key(far[0]))

    stub_ids = {id(w) for w in net.stubs}
    junctions = {_key(_at(j)) for j in sexpr.children(editor.tree, "junction")}
    for key in net.pins:
        if key not in reached or key in junctions:
            return None, hand
        if any(id(w) not in stub_ids for w in ends.get(key, [])):
            return None, hand
    return net, None


def _collect_drawn(editor, text, labels, pins_of_net) -> tuple[_Net | None, str | None]:
    """A net that is partly drawn: its wires, the label kept, what goes.

    Connectivity follows KiCad: a wire joins another where an end of one
    lies on the other, and a pin, label or junction joins every wire under
    it. Plain crossings do not join.
    """
    hand = "connected by hand-drawn wiring KiCad joins in a way this tool does not follow; left as drawn"
    net = _Net(text, pins=dict(pins_of_net))
    junctions = {_key(_at(j)) for j in sexpr.children(editor.tree, "junction")}
    ends_of: dict[int, tuple] = {}
    wires = []
    for w in sexpr.children(editor.tree, "wire"):
        pts = [_key(e) for e in _wire_ends(w)]
        if len(pts) == 2 and pts[0] != pts[1]:
            ends_of[id(w)] = (pts[0], pts[1])
            wires.append(w)

    def touches(p, w) -> bool:
        a, b = ends_of[id(w)]
        return p in (a, b) or _on_segment(p, a, b)

    label_at = {id(lab): _key(_at(lab)) for lab in labels}
    points = set(net.pins) | set(label_at.values())
    mine: list = []
    grew = True
    while grew:
        grew = False
        for w in wires:
            if any(w is m for m in mine):
                continue
            if any(touches(p, w) for p in points):
                mine.append(w)
                a, b = ends_of[id(w)]
                points |= {a, b} | {j for j in junctions if touches(j, w)}
                grew = True
    if not mine:
        return None, hand

    def on_mine(p, wires_) -> bool:
        return any(touches(p, w) for w in wires_)

    # Keep one label that sits on the wiring, preferring one that is not
    # the only thing at a loose wire end (that end would then dangle).
    def loose_end(p, wires_) -> bool:
        ends = [w for w in wires_ if p in ends_of[id(w)]]
        mids = [w for w in wires_ if _on_segment(p, *ends_of[id(w)])]
        return len(ends) == 1 and not mids and p not in net.pins and p not in junctions

    on_wire = [lab for lab in labels if on_mine(label_at[id(lab)], mine)]
    if not on_wire:
        return None, hand
    on_wire.sort(key=lambda lab: loose_end(label_at[id(lab)], mine))
    net.keep = on_wire[0]
    net.labels = [lab for lab in labels if lab is not net.keep]
    keep_at = label_at[id(net.keep)]

    # Wires that only led to a removed label dangle: take them away, then
    # whatever dangles after that, down to a pin, a junction or a branch.
    kept = list(mine)
    pruned = True
    while pruned:
        pruned = False
        for w in list(kept):
            others = [o for o in kept if o is not w]
            for p in ends_of[id(w)]:
                attached = (
                    p in net.pins or p in junctions or p == keep_at
                    or any(touches(p, o) for o in others)
                )
                if not attached:
                    kept.remove(w)
                    net.stubs.append(w)
                    pruned = True
                    break
    if not kept:  # nothing drawn was left: a plain labelled net after all
        net.labels = list(labels)
        net.keep = None
        return net, None
    net.wires = kept

    # Group the kept wires, and the pins on them.
    groups: list[list] = []
    for w in kept:
        a, b = ends_of[id(w)]
        joined = [
            g for g in groups
            if any(touches(a, o) or touches(b, o) or any(touches(p, w) for p in ends_of[id(o)])
                   or any(touches(j, w) and touches(j, o) for j in junctions) for o in g)
        ]
        merged = [w]
        for g in joined:
            merged += g
            groups.remove(g)
        groups.append(merged)
    for g in groups:
        net.islands.append({
            "wires": g,
            "pins": {k for k in net.pins if any(touches(k, w) for w in g)},
        })
    if not any(on_mine(keep_at, i["wires"]) for i in net.islands):
        return None, hand
    for i in net.islands:
        for w in i["wires"]:
            if any(_cell(e) is None for e in ends_of[id(w)]):
                return None, "part of its drawn wiring is off the 1.27 mm grid; left as drawn"
    return net, None


def _island_cells(editor, net: _Net, grid: Grid):
    """Where new wires may meet each island, what they must not touch, and
    how many wire arms and pins already meet at each cell of the drawing."""
    junctions = {_cell(_at(j)) for j in sexpr.children(editor.tree, "junction")}
    pin_cells = {_cell(p) for p, _ in net.pins.values()}
    keep_cell = _cell(_at(net.keep)) if net.keep is not None else None
    arms: dict[Cell, int] = {}
    goals: list[set[Cell]] = []
    drawn: set[Cell] = set()
    for island in net.islands:
        cells: set[Cell] = set()
        for w in island["wires"]:
            a, b = (_cell(e) for e in _wire_ends(w)[:2])
            arms[a] = arms.get(a, 0) + 1
            arms[b] = arms.get(b, 0) + 1
            if a[0] != b[0] and a[1] != b[1]:
                continue  # a diagonal wire: nothing is joined to its middle
            step = ((b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1]))
            span = abs(a[0] - b[0]) + abs(a[1] - b[1])
            run = [(a[0] + step[0] * k, a[1] + step[1] * k) for k in range(span + 1)]
            for c in run[1:-1]:
                arms[c] = arms.get(c, 0) + 2
            cells.update(run)
        drawn |= cells
        goals.append({
            c for c in cells
            if c not in pin_cells and c not in junctions and c != keep_cell
            and c not in grid.horizontal and c not in grid.vertical and c not in grid.forbidden
            and c not in grid.blocked
        })
    for c in pin_cells:
        arms[c] = arms.get(c, 0) + 1
    island_pins = {_cell(k) for i in net.islands for k in i["pins"]}
    avoid = (drawn - set().union(*goals)) | island_pins
    if keep_cell is not None:
        avoid.add(keep_cell)
    return goals, avoid, arms


# --- the obstacle map ----------------------------------------------------


def _hidden(prop) -> bool:
    """A field KiCad does not draw: (hide yes) on it or in its effects."""
    def hides(node) -> bool:
        return node == sexpr.Sym("hide") or (isinstance(node, list) and bool(node) and node[0] == sexpr.Sym("hide")
                                              and (len(node) < 2 or str(node[1]) == "yes"))
    effects = sexpr.child(prop, "effects") or []
    return any(hides(n) for n in prop) or any(hides(n) for n in effects)


def drawn_way(placed: PlacedSymbol, upright: bool) -> tuple[int, int]:
    """Which way left-justified text of a field runs on the sheet: KiCad turns it with the part."""
    a = math.radians(placed.angle)
    x, y = (0.0, 1.0) if upright else (1.0, 0.0)  # library frame, y up
    x, y = x * math.cos(a) - y * math.sin(a), x * math.sin(a) + y * math.cos(a)
    dx, dy = placed._mirrored(x, -y)
    return round(dx), round(dy)


def field_box(placed: PlacedSymbol, prop) -> tuple[float, float, float, float]:
    """The room a field's text takes on the sheet, from its justification: centred without one."""
    at = [float(v) for v in sexpr.values(prop, "at")]
    dx, dy = drawn_way(placed, upright=len(at) > 2 and round(at[2]) % 180 == 90)
    words = {str(j) for j in sexpr.values(sexpr.child(prop, "effects") or [], "justify")}
    long = len(str(prop[2])) * TEXT_WIDTH
    back = 0.0 if "left" in words else long if "right" in words else long / 2
    ends = [(at[0] + dx * k, at[1] + dy * k) for k in (-back, long - back)]
    x0, y0, x1, y1 = _bounds(ends)
    return (x0, y0 - 1.27, x1, y1 + 1.27) if dx else (x0 - 1.27, y0, x1 + 1.27, y1)


def _static_signature(editor: SchematicEditor) -> tuple:
    """What the fixed layer of the grid depends on: symbols, their fields, texts, sheets."""
    sig: list = [editor.page_size(), id(sexpr.child(editor.tree, "lib_symbols"))]
    for symbol in sexpr.children(editor.tree, "symbol"):
        sig.append((id(symbol), str(sexpr.value(symbol, "lib_id", "")), tuple(sexpr.values(symbol, "at") or ()),
                    str(sexpr.value(symbol, "unit", "")), str(sexpr.value(symbol, "mirror", "")),
                    tuple((tuple(sexpr.values(p, "at") or ()), str(p[2]) if len(p) > 2 else "", _hidden(p))
                          for p in sexpr.children(symbol, "property"))))
    for text in sexpr.children(editor.tree, "text"):
        sig.append((id(text), str(text[1]), tuple(sexpr.values(text, "at") or ())))
    for sheet in sexpr.children(editor.tree, "sheet"):
        sig.append((id(sheet), tuple(sexpr.values(sheet, "at") or ()), tuple(sexpr.values(sheet, "size") or ())))
    return tuple(sig)


def _static_layer(editor: SchematicEditor, index: SymbolIndex) -> tuple[Grid, set[Cell]]:
    """The cells that do not change while nets are routed: page edges, parts, their fields, texts, sheets."""
    w, h = editor.page_size()
    grid = Grid(int(w / GRID) + 1, int(h / GRID) + 1)
    area = editor.drawing_area()
    title = editor.title_block()
    for cx in range(grid.cols):
        for cy in range(grid.rows):
            x, y = cx * GRID, cy * GRID
            if not (area[0] <= x <= area[2] and area[1] <= y <= area[3]) or (
                title[0] <= x <= title[2] and title[1] <= y <= title[3]
            ):
                grid.block((cx, cy))

    embedded = {
        str(n[1]): n
        for n in sexpr.children(sexpr.child(editor.tree, "lib_symbols") or [], "symbol")
        if len(n) > 1
    }
    bodies: set[Cell] = set()

    def body(cell: Cell) -> None:
        grid.block(cell)
        bodies.add(cell)

    for symbol in sexpr.children(editor.tree, "symbol"):
        lib_id = str(sexpr.value(symbol, "lib_id", ""))
        at = sexpr.values(symbol, "at")
        if not lib_id or not at:
            continue
        unit = int(sexpr.value(symbol, "unit", 1) or 1)
        mirror = sexpr.value(symbol, "mirror")
        placed = PlacedSymbol("", "", lib_id, x=float(at[0]), y=float(at[1]),
                              angle=float(at[2]) if len(at) > 2 else 0.0, unit=unit, uuid="",
                              mirror=str(mirror) if mirror else None)
        definition = embedded.get(lib_id)
        if definition is not None:
            outline = [placed.to_canvas(px, py) for px, py in _local_points(definition, unit, include_pins=False)]
            _fill(grid, _bounds(outline), body)
        try:
            pins = [p for p in _symbol_pins(index, embedded, symbol) if p.unit in (0, unit)]
        except ToolInputError:
            pins = []
        for pin in pins:
            point = _cell(placed.pin_point(pin))
            if point is None:
                continue
            grid.forbid(point)
            # The pin's own line, from its end toward the body: never run along it.
            dx, dy = placed.pin_outward(pin)
            inward = (-round(dx), -round(dy))
            for k in range(1, max(1, round(pin.length / GRID)) + 1):
                body((point[0] + inward[0] * k, point[1] + inward[1] * k))
        for prop in sexpr.children(symbol, "property"):
            p_at = sexpr.values(prop, "at")
            if p_at and not _hidden(prop):
                _fill(grid, field_box(placed, prop), grid.soften)

    for text in sexpr.children(editor.tree, "text"):
        at = sexpr.values(text, "at")
        if at:
            _fill(grid, _text_box(float(at[0]), float(at[1]), 0.0, str(text[1])), grid.soften)
    for sheet in sexpr.children(editor.tree, "sheet"):
        at, size = sexpr.values(sheet, "at"), sexpr.values(sheet, "size")
        if at and size:
            x, y = float(at[0]), float(at[1])
            _fill(grid, (x, y, x + float(size[0]), y + float(size[1])), grid.block)
    return grid, bodies


def _grid(editor: SchematicEditor, index: SymbolIndex, net: _Net) -> Grid:
    """Everything on the sheet except `net`'s own labels and stubs, as router cells.

    The fixed layer (parts, fields, texts, sheets) is built once per editor and
    reused while those stay put; wires, labels and junctions, which routing
    changes, are added for each net.
    """
    sig = _static_signature(editor)
    cached = getattr(editor, "_static_grid", None)
    if cached is None or cached[0] != sig:
        cached = (sig, *_static_layer(editor, index))
        editor._static_grid = cached
    grid, bodies = cached[1].copy(), cached[2]
    own = {_cell(p) for p, _ in net.pins.values()}
    removed = {id(n) for n in net.labels + net.stubs + net.wires}

    for kind in ("label", "global_label", "hierarchical_label"):
        for label in sexpr.children(editor.tree, kind):
            if id(label) in removed:
                continue
            at = sexpr.values(label, "at")
            cell = _cell(_at(label))
            if cell is not None:
                grid.forbid(cell)
            _fill(grid, _text_box(float(at[0]), float(at[1]), float(at[2]) if len(at) > 2 else 0.0,
                                  str(label[1])), grid.soften)
    for kind in ("junction", "no_connect"):
        for node in sexpr.children(editor.tree, kind):
            if id(node) in removed:
                continue
            cell = _cell(_at(node))
            if cell is not None:
                grid.forbid(cell)
    for wire in sexpr.children(editor.tree, "wire"):
        if id(wire) in removed:
            continue
        a, b = (_cell(e) for e in _wire_ends(wire)[:2])
        if a is None or b is None:
            _fill(grid, _bounds(_wire_ends(wire)), grid.block)
        else:
            grid.add_wire(a, b)

    # Our own pins are where the route starts and ends, whatever sits there.
    for cell in own:
        grid.blocked.discard(cell)
        grid.forbidden.discard(cell)

    # Prefer a cell of clearance around other nets' pins, labels and wires and
    # around part bodies: wires 1.27 mm apart read as touching when printed.
    crowded = grid.forbidden | grid.horizontal | grid.vertical | bodies
    for (cx, cy) in crowded:
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            n = (cx + dx, cy + dy)
            if n not in crowded and n not in own and grid.inside(n) and n not in grid.blocked:
                grid.near.add(n)
    return grid


def _fill(grid: Grid, box: tuple[float, float, float, float], mark) -> None:
    for cx in range(int(box[0] // GRID), int(-(-box[2] // GRID)) + 1):
        for cy in range(int(box[1] // GRID), int(-(-box[3] // GRID)) + 1):
            x, y = cx * GRID, cy * GRID
            if box[0] <= x <= box[2] and box[1] <= y <= box[3] and grid.inside((cx, cy)):
                mark((cx, cy))


# --- writing the result --------------------------------------------------


def _apply(editor: SchematicEditor, net: _Net, runs, junctions, spot: tuple[Cell, float]) -> None:
    removed = {id(n) for n in net.labels + net.stubs}
    editor.tree[:] = [n for n in editor.tree if id(n) not in removed]
    builder = editor._builder()
    for a, b in runs:
        builder.add_wire(_mm(a), _mm(b))
    for j in junctions:
        builder.add_junction(_mm(j))
    if spot is not None:
        anchor, angle = spot
        builder.add_label(net.name, _mm(anchor), angle, ["right" if angle == 180 else "left", "bottom"])
    editor._merge(builder)


def _label_spot(runs, junctions, grid: Grid, pins: set[Cell], text: str = "") -> tuple[Cell, float] | None:
    """Where the one kept label goes: on this net's wire, touching nothing else.

    A label joins every wire under its anchor, so a spot where the new route
    crosses another net's wire would short the two -- the reason this is not
    simply "the middle of the longest run". Pins and junctions are avoided
    too, for legibility. Horizontal runs first, longest first, so the name
    reads along the wire. Of these the first where `text` covers no part, wire
    or other text, if there is one.
    """
    taken = pins | set(junctions)
    things = grid.blocked | grid.soft
    drawn = things | grid.horizontal | grid.vertical | grid.forbidden
    for a, b in runs:
        drawn |= {(x, y) for x in range(min(a[0], b[0]), max(a[0], b[0]) + 1)
                  for y in range(min(a[1], b[1]), max(a[1], b[1]) + 1)}
    reach = math.ceil(len(text) * TEXT_WIDTH / GRID)
    first = None

    def clear(c: Cell, dx: int, dy: int) -> bool:
        """Whether text from `c` along (dx, dy) runs into nothing, on its own line and the one it stands beside."""
        side = (0, -1) if dx else (-1, 0)
        way = [(c[0] + dx * n, c[1] + dy * n) for n in range(1, reach + 1)]
        return not any(p in things or (p[0] + side[0], p[1] + side[1]) in drawn for p in way)

    ordered = sorted(
        runs,
        key=lambda r: (r[0][1] != r[1][1], -(abs(r[0][0] - r[1][0]) + abs(r[0][1] - r[1][1]))),
    )
    for a, b in ordered:
        step = ((b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1]))
        span = abs(a[0] - b[0]) + abs(a[1] - b[1])
        for k in range(1, span):  # interior cells only: ends are corners, pins or joins
            c = (a[0] + step[0] * k, a[1] + step[1] * k)
            if c in taken or c in grid.horizontal or c in grid.vertical or c in grid.forbidden:
                continue
            level = a[1] == b[1]
            first = first or (c, 0.0 if level else 90.0)
            # The text stands on the wire, one row above it or one column left of it;
            # beside an upright wire too short for it, it may read level, on either side.
            if not level and clear(c, 0, -1):
                return c, 90.0
            if clear(c, 1, 0):
                return c, 0.0
            if not level and clear(c, -1, 0):
                return c, 180.0
    return first


# --- small helpers -------------------------------------------------------


def _netlist(install, path: Path) -> dict:
    result = kcli.export_netlist(install, path, output=path.with_suffix(".net.xml"))
    if not result.get("output_file"):
        raise ToolInputError(
            f"kicad-cli could not export a netlist for {path.name}: {result.get('stderr') or result.get('stdout')}",
            remedy="Run schematic_netlist on the file to see what KiCad reports.",
        )
    return kcli.parse_kicadxml_netlist(result["output_file"])


def _erc_count(install, path: Path) -> int:
    return kcli.erc_violation_count(install, path)


_PIN_NAMED = re.compile(r"(unconnected|Net)-\(")


def _connectivity(netlist: dict, same_pin_names: bool = True) -> dict[str, frozenset]:
    out = {}
    for n in netlist["nets"]:
        nodes = frozenset((x["reference"], x["pin"]) for x in n["nodes"])
        name = n["name"]
        if not same_pin_names and nodes and _PIN_NAMED.match(name):
            name = "net of {}.{}".format(*min(nodes))
        out[name] = nodes
    return out


def _connectivity_diff(before: dict, after: dict, same_pin_names: bool = True) -> list[str]:
    a, b = _connectivity(before, same_pin_names), _connectivity(after, same_pin_names)
    return sorted(name for name in set(a) | set(b) if a.get(name) != b.get(name))


def _cell(p: Point) -> Cell | None:
    cx, cy = p[0] / GRID, p[1] / GRID
    rx, ry = round(cx), round(cy)
    if abs(cx - rx) > 1e-3 or abs(cy - ry) > 1e-3:
        return None
    return (rx, ry)


def _mm(c: Cell) -> Point:
    return (round(c[0] * GRID, 4), round(c[1] * GRID, 4))


def _key(p: Point) -> tuple[float, float]:
    return (round(p[0], 2), round(p[1], 2))


def _at(node) -> Point:
    at = sexpr.values(node, "at")
    return (float(at[0]), float(at[1]))
