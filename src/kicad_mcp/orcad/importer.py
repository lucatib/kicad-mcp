"""import_orcad: an OrCAD Capture .DSN to a KiCad project, checked against Capture's own connectivity.

Capture stores, for every placed pin, the id of the wire it is attached to,
and for every wire the id of its net; named nets carry their names. That is a
netlist independent of geometry. After writing the project, KiCad's own
netlist (kicad-cli) is compared with it pin by pin, so `aligned` says the
drawing KiCad reads connects exactly what Capture connected.
"""

from __future__ import annotations

import itertools
import json
import re
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

from .. import cli, sexpr
from ..errors import ToolInputError
from ..sexpr import make
from . import board as pcb_board
from . import dsn, layout
from .footprints import map_footprint
from .to_kicad import SheetWriter, SymbolLibrary, bus_members, is_global_power, uid

CAP = 50
COPY = "\x00"            # after a designator several parts carry: which of them


def _page_files(design: dsn.Design, root: str) -> list[str]:
    """A file name per page, none twice (also on Windows, where case does not tell files apart)."""
    taken = {root.lower()}
    out = []
    for i, page in enumerate(design.pages):
        stem = re.sub(r"[^A-Za-z0-9_\-]+", "_", " ".join(filter(None, (page.scope, page.name)))).strip("_")
        stem = stem or f"page{i}"
        name, k = stem, 1
        while name.lower() in taken:
            k += 1
            name = f"{stem}_{k}"
        taken.add(name.lower())
        out.append(f"{name}.kicad_sch")
    return out


def _global_names(design: dsn.Design) -> set[str]:
    """Names that need a global label; a block's page keeps its names to itself."""
    pages_of: dict[str, set[int]] = defaultdict(set)
    names = set()
    for i, p in enumerate(design.pages):
        if p.scope:
            continue
        for w in p.wires:
            for a in w.aliases:
                pages_of[a[0]].add(i)
        for g in p.ports + p.offpage:
            names.add(g.name)
        for g in p.globals:
            names.add(g.name)
    names |= {n for n, s in pages_of.items() if len(s) > 1}
    return names


def _unify_case(design: dsn.Design) -> None:
    """One spelling per net name: Capture joins +5V and +5v, KiCad keeps them apart."""
    seen: dict[str, Counter] = defaultdict(Counter)
    for p in design.pages:
        seen_here = [a[0] for w in p.wires for a in w.aliases] + [g.name for g in p.globals + p.ports + p.offpage]
        for n in seen_here:
            seen[n.upper()][n] += 1
    pick = {n: names.most_common(1)[0][0] for names in seen.values() if len(names) > 1 for n in names}
    if not pick:
        return
    for p in design.pages:
        for w in p.wires:
            w.aliases[:] = [(pick.get(a[0], a[0]), *a[1:]) for a in w.aliases]
        for g in p.globals + p.ports + p.offpage:
            g.name = pick.get(g.name, g.name)


def _duplicated(design: dsn.Design) -> set[str]:
    """Designators several placed parts carry (R77 twice, every U?): the pins of one are not the other's."""
    placed = Counter((i.reference, i.unit) for p in design.pages for i in p.instances)
    return {ref for (ref, _unit), n in placed.items() if n > 1}


def _pin_number(design: dsn.Design, inst: dsn.Instance, idx: int) -> str:
    return design.pin_number(inst.symbol, inst.library, inst.package, inst.unit, idx)


def _number_from_board(design: dsn.Design, board) -> None:
    """For parts drawn without pin numbers: do the board's pads carry the pins' names or their order?"""
    pads = {c.reference: {p.name for p in board.footprints[c.footprint].pins} for c in board.components}
    votes: dict[tuple, int] = defaultdict(int)
    for page in design.pages:
        for inst in page.instances:
            part = design.part(inst.symbol, inst.library)
            if part and inst.reference in pads:
                mine = pads[inst.reference]
                votes[(inst.symbol, inst.library, inst.package)] += (
                    sum(str(p.index) in mine for p in part.pins) - sum(p.name in mine for p in part.pins))
    for key, vote in votes.items():
        if vote:
            design.by_index[key] = vote > 0


def orcad_netlist(design: dsn.Design) -> dict[str, set[tuple[str, str]]]:
    """Capture's connectivity from its stored ids: net -> {(reference, pin number)}.

    Wires carry a net id; pins the id of the wire they sit on. Nets with a name
    join across pages (Capture's flat schematic folder); unnamed ones stay on
    their page. The page of a hierarchical block has names of its own, joined to
    the parent's nets at the block's pins only. Pins no wire touches but that meet another pin or a global's
    connection point directly are joined by position.
    """
    parent: dict = {}

    def find(a):
        parent.setdefault(a, a)
        while parent[a] != a:
            parent[a] = parent[parent[a]]
            a = parent[a]
        return a

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    pins_at: dict = {}
    twice = _duplicated(design)
    copy = itertools.count(1)
    for pi, page in enumerate(design.pages):
        wire_net = {w.id: w.net for w in page.wires}
        # a power net's name is the whole design's, also on a block's page
        power = {g.name for g in page.globals}
        scope = lambda n: "" if n in power else page.scope  # noqa: E731, B023
        for w in page.wires:
            key = ("net", pi, w.net)
            find(key)
            for name in page.nets.get(w.net, []):
                union(key, ("name", scope(name), name))
            for a in w.aliases:
                union(key, ("name", scope(a[0]), a[0]))
        loose: dict[tuple[int, int], list] = defaultdict(list)
        for inst in page.instances:
            part = design.part(inst.symbol, inst.library)
            hidden = {p.index: p.name for p in part.pins if is_global_power(p)} if part else {}
            ref = f"{inst.reference}{COPY}{next(copy)}" if inst.reference in twice else inst.reference
            for idx, px, py, wire in inst.pins:
                pin = (ref, _pin_number(design, inst, idx))
                find(("pin",) + pin)
                if idx in hidden:
                    union(("pin",) + pin, ("name", "", hidden[idx]))
                pins_at[("pin",) + pin] = True
                if wire and wire in wire_net:
                    union(("pin",) + pin, ("net", pi, wire_net[wire]))
                loose[(px, py)].append(("pin",) + pin)
        for w in page.wires:
            for end in ((w.x1, w.y1), (w.x2, w.y2)):
                if end in loose:
                    loose[end].append(("net", pi, w.net))
        for block in page.blocks:
            if block.child is None:
                continue
            named = {p.index: p.name for p in block.part.pins}
            for idx, px, py, wire in block.pins:
                port = named.get(idx, "")
                net = wire_net.get(wire)
                inner = bus_members(port)
                if inner:       # member by member, in order
                    outer = next((m for n in page.nets.get(net, []) if len(m := bus_members(n)) == len(inner)), inner)
                    for a, b in zip(outer, inner):
                        union(("name", page.scope, a), ("name", block.child.scope, b))
                    continue
                if net is not None:
                    union(("name", block.child.scope, port), ("net", pi, net))
                loose[(px, py)].append(("name", block.child.scope, port))
        from .to_kicad import graphic_offset, orc
        for g in page.globals + page.ports + page.offpage:
            sym = design.symbols.get(g.symbol)
            pins = sym.props.get("pins", []) if sym else []
            if not pins:
                continue
            code = g.rotation | (4 if g.mirror else 0)
            ox, oy = graphic_offset(code, g.w, g.h, g.x, g.y)
            tx, ty = orc(code, *pins[0].hot)
            at = (round(ox + tx), round(oy + ty))
            loose[at].append(("name", "" if g.kind == dsn.GLOBAL else page.scope, g.name))
            for w in page.wires:        # the net may carry another name: VSS and GND tied on this page
                if min(w.x1, w.x2) <= at[0] <= max(w.x1, w.x2) and min(w.y1, w.y2) <= at[1] <= max(w.y1, w.y2) \
                        and (at[0] - w.x1) * (w.y2 - w.y1) == (at[1] - w.y1) * (w.x2 - w.x1):
                    loose[at].append(("net", pi, w.net))
        for items in loose.values():
            for other in items[1:]:
                union(items[0], other)
    groups: dict = defaultdict(set)
    names: dict = {}
    for key in parent:
        root = find(key)
        if key[0] == "pin":
            groups[root].add((key[1], key[2]))
        elif key[0] == "name":
            names[root] = key[2]
    out = {}
    for root, pins in groups.items():
        label = names.get(root) or f"~N{len(out):04d}"
        out[label if label not in out else f"{label}#{len(out)}"] = pins
    return out


def shared_pin_labels(design: dsn.Design, nets: dict[str, set]) -> dict[int, list]:
    """Labels that give unwired copies of a multi-unit part's shared pins their net.

    Capture draws supply pins in every unit of a package and wires them in one;
    the pad is one, so the netlister takes the wired copy. KiCad nets every copy
    on its own, so the unwired ones get a label with the net's name at the pin
    end (and, for an unnamed net, the wired copy one too).
    -> page index -> [(x, y, dx, dy, name, global)]
    """
    from .to_kicad import orc
    net_of = {pin: name for name, pins in nets.items() for pin in pins}
    copies: dict[str, list] = defaultdict(list)
    for pi, page in enumerate(design.pages):
        for inst in page.instances:
            copies[inst.reference].append((pi, inst))
    out: dict[int, list] = defaultdict(list)
    twice = _duplicated(design)
    for ref, items in copies.items():
        if len(items) < 2 or ref in twice:
            continue
        seen: dict[str, list] = defaultdict(list)
        for pi, inst in items:
            part = design.part(inst.symbol, inst.library)
            byidx = {p.index: p for p in part.pins} if part else {}
            for idx, px, py, wire in inst.pins:
                num = _pin_number(design, inst, idx)
                pin = byidx.get(idx)
                if pin is not None and is_global_power(pin):
                    continue
                d = orc(inst.orientation & 7, pin.hot[0] - pin.start[0], pin.hot[1] - pin.start[1]) if pin else (1, 0)
                seen[num].append((pi, px, py, d, bool(wire)))
        for num, uses in seen.items():
            if len(uses) < 2 or all(u[4] for u in uses) or not any(u[4] for u in uses):
                continue
            name = net_of.get((ref, num), "")
            scoped = any(design.pages[u[0]].scope for u in uses)     # its name means nothing outside
            named = name and not name.startswith("~") and not scoped
            if not named:
                name = f"{ref}_{num}"
            pages = {u[0] for u in uses}
            for pi, px, py, d, wired in uses:
                if wired and named:
                    continue
                out[pi].append((px, py, d[0], d[1], name, len(pages) > 1 or named))
    return out


def compare(orcad: dict[str, set], kicad: dict[str, set]) -> dict:
    """Pin-level comparison of two netlists (by membership, not by name).

    KiCad's netlist cannot tell the parts that share a designator apart, so a net that holds one of
    their pins matches a net with the very same pins.
    """
    same = Counter(frozenset(pins) for pins in kicad.values())
    k_of = {}
    for n, pins in kicad.items():
        for p in pins:
            k_of[p] = n
    issues = []
    matched = 0
    for name, pins in sorted(orcad.items()):
        plain = frozenset((ref.split(COPY)[0], pin) for ref, pin in pins)
        if len(pins) < 2 or len(plain) < 2:
            continue
        if plain != pins and same[plain]:
            same[plain] -= 1
            matched += 1
            continue
        pins = plain
        knets = {k_of.get(p) for p in pins}
        if len(knets) == 1 and None not in knets:
            extra = kicad[next(iter(knets))] - pins
            if not extra:
                matched += 1
                continue
            issues.append({"orcad_net": name, "kicad_net": next(iter(knets)),
                           "extra_in_kicad": sorted(f"{r}.{p}" for r, p in extra)[:20]})
        else:
            split = defaultdict(list)
            for p in sorted(pins):
                split[k_of.get(p) or "(unconnected)"].append(f"{p[0]}.{p[1]}")
            issues.append({"orcad_net": name, "split_in_kicad": dict(split)})
    return {"orcad_nets": matched + len(issues), "matched": matched, "mismatches": len(issues), "issues": issues}


def _project_json(name: str) -> str:
    return json.dumps({"meta": {"filename": f"{name}.kicad_pro", "version": 3},
                       "schematic": {"legacy_lib_dir": "", "legacy_lib_list": []},
                       "sheets": [], "text_variables": {}}, indent=2) + "\n"


def _similarity(design: dsn.Design, board) -> float:
    """How much of a schematic and a board is the same parts: by reference, and by reference and value."""
    mine, both = set(), set()
    for page in design.pages:
        for inst in page.instances:
            mine.add(inst.reference)
            both.add((inst.reference, inst.value.strip().upper()))
    theirs = {c.reference for c in board.components}
    pairs = {(c.reference, c.value.strip().upper()) for c in board.components}
    if not mine or not theirs:
        return 0.0
    return len(mine & theirs) / len(mine | theirs) + len(both & pairs) / len(both | pairs)


def schematic_for_board(design: dsn.Design, board) -> dsn.Design:
    """The schematic of the .DSN the board was made from: its root one unless another holds the board's parts."""
    best, score = design, _similarity(design, board)
    for view in design.schematics:
        if view == design.schematic:
            continue
        other = dsn.read(design.path, view)
        found = _similarity(other, board)
        if found > score * 1.05 + 0.02:
            best, score = other, found
    return best


def convert(install, source: str | Path, output_dir: str | Path | None = None, project_name: str | None = None,
            overwrite: bool = False, board: str | Path | bool | None = None,
            schematic: str | None = None) -> dict:
    src = Path(source).expanduser()
    if src.is_dir():
        found = sorted(p for p in src.iterdir() if p.suffix.lower() == ".dsn" and p.is_file())
        if not found:
            raise ToolInputError(f"No .DSN design in {src}.", remedy="Pass the Capture .DSN file itself.")
        if len(found) > 1:
            raise ToolInputError("More than one .DSN in the folder: " + ", ".join(p.name for p in found),
                                 remedy="Pass the one to import.")
        src = found[0]
    design = dsn.read(src, schematic)
    name = re.sub(r"[^A-Za-z0-9_\-.]+", "_", project_name or src.stem).strip("_") or "orcad"
    out = Path(output_dir).expanduser() if output_dir else src.parent / f"{name}_kicad"
    if out.exists() and any(out.iterdir()) and not overwrite:
        raise ToolInputError(f"{out} is not empty.", remedy="Pass overwrite=True, or another output_dir.")
    out.mkdir(parents=True, exist_ok=True)
    version = cli.schematic_format_version(install)

    # The Layout board: given, found beside the design, or not wanted (False).
    max_file = None
    if board is not False:
        max_file = Path(board).expanduser() if isinstance(board, (str, Path)) else layout.find_board(src)
        if max_file is not None and not max_file.is_file():
            raise ToolInputError(f"No Layout board at {max_file}.", remedy="Pass the .MAX file, or board=False.")
    pcb_layout = layout.read(max_file) if max_file else None
    if pcb_layout is not None and schematic is None and len(design.schematics) > 1:
        design = schematic_for_board(design, pcb_layout)
    if not design.pages:
        raise ToolInputError(f"{src.name}: no readable page in schematic {design.schematic!r}.",
                             remedy="; ".join(design.warnings[:3]) or "It is an empty design.")
    _unify_case(design)
    board_fps = {}
    if pcb_layout:
        board_fps = pcb_board.footprint_ids(pcb_layout, name)
        _number_from_board(design, pcb_layout)

    lib = SymbolLibrary(design, name)
    fps: dict[str, tuple[str, str]] = {}
    unmapped: dict[str, int] = defaultdict(int)
    for page in design.pages:
        for inst in page.instances:
            pkg = design.package(inst.package, inst.library)
            orc_fp = inst.props.get("PCB Footprint", "") or (pkg.footprint if pkg else "")
            key = orc_fp + "|" + inst.package
            if key not in fps:
                fps[key] = map_footprint(orc_fp, inst.package, str(Path(install.share_dir) / "footprints"))
            if not fps[key][0] and inst.reference not in board_fps:
                unmapped[orc_fp or "(none)"] += 1
    root_uuid = uid("root", name)
    orc_nets = orcad_netlist(design)
    writer = SheetWriter(design, lib, name, root_uuid, version, _global_names(design), fps,
                         shared_pin_labels(design, orc_nets), board_footprints=board_fps)
    files = _page_files(design, name)
    # sheet paths: a page under the root, a block's page under the page that holds the block
    paths: dict[int, str] = {}
    names: dict[int, tuple[str, ...]] = {}
    for i, page in enumerate(design.pages):
        if not page.scope:
            paths[i], names[i] = f"/{root_uuid}/{uid('sheet', name, page.name)}", (page.name,)
        for block in page.blocks:
            if block.child is not None:
                j = next(k for k, p in enumerate(design.pages) if p is block.child)
                paths[j] = f"{paths[i]}/{uid('sheet', name, page.scope, page.name, block.reference)}"
                names[j] = names[i] + (block.reference,)
    children = {id(p): (files[i], paths[i].rsplit("/", 1)[1], str(i + 2)) for i, p in enumerate(design.pages)}
    sheet_nodes = []
    for i, page in enumerate(design.pages):
        fname, sheet_uuid = files[i], paths[i].rsplit("/", 1)[1]
        doc = writer.page_doc(page, i, paths[i], children)
        (out / fname).write_text(sexpr.dumps(doc), encoding="utf-8")
        if page.scope:
            continue
        col, row = len(sheet_nodes) % 4, len(sheet_nodes) // 4
        x, y = 25.4 + col * 63.5, 38.1 + row * 38.1
        sheet_nodes.append(make(
            "sheet", make("at", x, y), make("size", 50.8, 25.4), make("exclude_from_sim", sexpr.sym("no")),
            make("in_bom", sexpr.sym("yes")), make("on_board", sexpr.sym("yes")), make("dnp", sexpr.sym("no")),
            make("fields_autoplaced", sexpr.sym("yes")),
            make("stroke", make("width", 0.1524), make("type", sexpr.sym("solid"))),
            make("fill", make("color", 0, 0, 0, 0)), make("uuid", sheet_uuid),
            make("property", "Sheetname", page.name, make("at", x, y - 0.7, 0),
                 make("effects", make("font", make("size", 1.27, 1.27)), [sexpr.sym("justify"), sexpr.sym("left"), sexpr.sym("bottom")])),
            make("property", "Sheetfile", fname, make("at", x, y + 26, 0),
                 make("effects", make("font", make("size", 1.27, 1.27)), [sexpr.sym("justify"), sexpr.sym("left"), sexpr.sym("top")])),
            make("instances", make("project", name, make("path", f"/{root_uuid}", make("page", str(i + 2))))),
        ))
    root = make("kicad_sch", make("version", version), make("generator", "kicad_mcp"),
                make("generator_version", "10.0"), make("uuid", root_uuid), make("paper", "A4"),
                make("title_block", make("title", design.schematic or name),
                     make("comment", 1, f"Imported from OrCAD Capture: {src.name}")),
                make("lib_symbols"))
    root += sheet_nodes
    root.append(make("sheet_instances", make("path", "/", make("page", "1"))))
    root_file = out / f"{name}.kicad_sch"
    root_file.write_text(sexpr.dumps(root), encoding="utf-8")
    (out / f"{name}.kicad_sym").write_text(lib.library_text(), encoding="utf-8")
    (out / "sym-lib-table").write_text(
        f'(sym_lib_table\n\t(version 7)\n\t(lib (name "{name}") (type "KiCad") (uri "${{KIPRJMOD}}/{name}.kicad_sym") '
        f'(options "") (descr "Symbols converted from {src.name}"))\n)\n', encoding="utf-8")
    pro = out / f"{name}.kicad_pro"
    if not pro.exists() or overwrite:
        pro.write_text(_project_json(name), encoding="utf-8")

    # check: KiCad's netlist against Capture's own
    from ..altium.verify import schematic_pin_nets
    kicad_nets = None
    try:
        kicad_nets = schematic_pin_nets(install, root_file)
        check = compare(orc_nets, kicad_nets)
    except cli.CliError as exc:
        check = {"error": str(exc)}
    refs_all = {i.reference for p in design.pages for i in p.instances}
    board_report = None
    if pcb_layout is not None:
        fields = _symbol_fields([out / f for f in files])
        board_report = _write_board(install, pcb_layout, out, name, kicad_nets or {}, refs_all, pro, fields,
                                    list(names.values()))
    erc = _erc(install, root_file)          # after the board, whose footprint library the symbols name

    parts = sum(len(p.instances) for p in design.pages)
    refs = {i.reference for p in design.pages for i in p.instances}
    report = {
        "source": str(src),
        "schematic_read": design.schematic,
        "schematics_in_file": {v: len(p) for v, p in design.schematics.items()},
        "project": str(pro),
        "schematic": str(root_file),
        "symbol_library": str(out / f"{name}.kicad_sym"),
        "pages": [{"name": p.name, "file": f, "parts": len(p.instances), "wires": len(p.wires),
                   "power": len(p.globals), "ports": len(p.ports) + len(p.offpage)}
                  for p, f in zip(design.pages, files)],
        "components": len(refs),
        "placed_units": parts,
        "symbols": len([n for n in lib.nodes if not n.startswith("PWR_")]),
        "power_symbols": len([n for n in lib.nodes if n.startswith("PWR_")]),
        "footprints_mapped": sum(1 for p in design.pages for i in p.instances
                                 if i.reference in board_fps
                                 or fps.get((i.props.get("PCB Footprint", "") or "") + "|" + i.package, ("",))[0]),
        "footprints_from_board": sum(1 for p in design.pages for i in p.instances if i.reference in board_fps),
        "footprints_unmapped": dict(sorted(unmapped.items(), key=lambda kv: -kv[1])),
        "aligned": bool(check.get("mismatches") == 0 and "error" not in check
                        and not design.unread_pages and not writer.report.get("skipped_parts")
                        and (board_report is None or board_report.get("aligned"))),
        "board": board_report,
        "netlist_check": {**check, "issues": check.get("issues", [])[:CAP]},
        "erc": erc,
        "unread_pages": design.unread_pages,
        "pin_numbers_used_twice": _pins_numbered_twice(design)[:CAP],
        "duplicate_references": sorted(_duplicated(design))[:CAP],
        "reader_warnings": design.warnings[:CAP],
        "notes": [dict(kind=k, items=(v if v and isinstance(v[0], dict) else sorted(set(v)))[:CAP]) for k, v in writer.report.items()],
    }
    (out / "import_report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    report["report_file"] = str(out / "import_report.json")
    return report


def _pins_numbered_twice(design: dsn.Design) -> list[dict]:
    """Parts whose library symbol gives one pin number to pins of different names: which of them is the pad is the
    designer's to say, and KiCad's netlist can show the pad on either one's net."""
    out = []
    for page in design.pages:
        for inst in page.instances:
            part = design.part(inst.symbol, inst.library)
            names: dict[str, set[str]] = defaultdict(set)
            for p in part.pins if part else []:
                names[_pin_number(design, inst, p.index)].add(p.name)
            out += [{"ref": inst.reference, "pin": n, "names": sorted(v)} for n, v in names.items() if len(v) > 1]
    return out


def _symbol_fields(sheets: list[Path]) -> dict[str, dict[str, str]]:
    """reference -> the fields its symbol carries, which KiCad's parity wants on the footprint too."""
    out: dict[str, dict[str, str]] = {}
    for f in sheets:
        doc = sexpr.parse(f.read_text(encoding="utf-8"))
        for sym in sexpr.children(doc, "symbol"):
            props = {sexpr.as_text(p[1]): sexpr.as_text(p[2]) for p in sexpr.children(sym, "property") if len(p) > 2}
            ref = props.pop("Reference", "")
            if ref and not ref.startswith("#"):
                props.pop("Footprint", None)
                out.setdefault(ref, {}).update(props)
    return out


def _board_net_name(net: str, sheets: list[tuple[str, ...]]) -> str:
    """The netlist's name as the board stores it: a "/" inside a sheet name is {slash} there."""
    for sheet in sorted(sheets, key=len, reverse=True):        # a block's sheet before the one it is on
        prefix = "/" + "/".join(sheet)
        if any("/" in s for s in sheet) and net.startswith(prefix + "/"):
            return "/" + "/".join(s.replace("/", "{slash}") for s in sheet) + net[len(prefix):]
    return net


def _write_board(install, pcb_layout, out: Path, name: str, kicad_nets: dict, sch_refs: set[str],
                 pro: Path, fields: dict, sheets: list[tuple[str, ...]]) -> dict:
    """The Layout board as <name>.kicad_pcb with its footprints in <name>.pretty, checked by KiCad's DRC."""
    from ..altium import verify  # noqa: PLC0415

    pin_nets = {pin: _board_net_name(net, sheets) for net, pins in kicad_nets.items() for pin in pins}
    pcb = out / f"{name}.kicad_pcb"
    written = pcb_board.write(pcb_layout, pcb, name, pin_nets, sch_refs, fields,
                              str(Path(install.share_dir) / "footprints"))
    w = written["writer"]
    (out / "fp-lib-table").write_text(
        f'(fp_lib_table\n\t(version 7)\n\t(lib (name "{name}") (type "KiCad") (uri "${{KIPRJMOD}}/{name}.pretty") '
        f'(options "") (descr "Footprints read from {pcb_layout.path.name}"))\n)\n', encoding="utf-8")
    data = json.loads(pro.read_text(encoding="utf-8"))
    rules = pcb_board.design_rules(pcb_layout, w)
    data.setdefault("board", {}).setdefault("design_settings", {}).update(rules["board"]["design_settings"])
    data["net_settings"] = {**data.get("net_settings", {}), **rules["net_settings"]}
    pro.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    stats = pcb_board.finish(pcb, written["vias_open"])

    placed = set(pcb_board.footprint_ids(pcb_layout, name))
    board_only = sorted(placed - sch_refs, key=_ref_key)
    missing = sorted(sch_refs - placed, key=_ref_key)
    # A pad whose number no symbol pin has: KiCad's netlist lists every pin, unconnected ones too.
    pads_without_pin = sorted((f"{c.reference}.{pin.name}" for c in pcb_layout.components
                               if c.reference in sch_refs and c.reference in placed
                               for pin in pcb_layout.footprints[c.footprint].pins
                               if (c.reference, pin.name) not in pin_nets), key=_ref_key)
    pads_of = {c.reference: {p.name for p in pcb_layout.footprints[c.footprint].pins} for c in pcb_layout.components}
    pins_without_pad = sorted((f"{ref}.{pin}" for ref, pin in pin_nets
                               if ref in pads_of and ref in placed and pin not in pads_of[ref]), key=_ref_key)
    unlike = {p.rsplit(".", 1)[0] for p in pads_without_pin + pins_without_pad}
    parity = None
    try:
        parity = verify.parity(install, pcb, set(board_only) | set(missing), output=out / "parity.json",
                               pad_refs=unlike)
    except cli.CliError as exc:
        parity = {"error": str(exc), "unexplained": []}
    if parity and missing:
        # KiCad names a missing footprint by its reference, which may hold spaces its pattern misses.
        parity["unexplained"] = [e for e in parity.get("unexplained", [])
                                 if not (e["type"] == "missing_footprint"
                                         and any(f" {r} (" in e["description"] for r in missing))]
    if parity and parity.get("unexplained"):
        parity["unexplained"] = [e for e in parity["unexplained"] if not _same_unconnected_pad(e)]
    drc = _drc(install, pcb, out / "drc.json")
    report = {
        "source": str(pcb_layout.path),
        "board": str(pcb),
        "footprint_library": str(out / f"{name}.pretty"),
        "layout_version": pcb_layout.version,
        **stats,
        "board_only_parts": board_only,
        "schematic_parts_not_on_board": missing,
        "pads_without_schematic_pin": pads_without_pin[:CAP],
        "schematic_pins_without_pad": pins_without_pad[:CAP],
        "layout_nets_without_kicad_net": written["layout_nets_without_kicad_net"][:CAP],
        "net_disagreements": w.report.get("net_disagreements", [])[:CAP],
        "parity": parity,
        "drc": drc,
        "notes": [dict(kind=k, items=v) for k, v in written["notes"].items() if k != "net_disagreements"],
    }
    report["aligned"] = bool(parity and not parity.get("error") and not parity.get("unexplained")
                             and not report["net_disagreements"] and not missing)
    return report


_UNCONNECTED = re.compile(r"Pad net \(unconnected-\((\S+?)-.*-Pad(\S+)\)\) doesn't match net given by schematic "
                          r"\(unconnected-\((\S+?)-.*-Pad(\S+)\)\)")


def _same_unconnected_pad(entry: dict) -> bool:
    """A pin no wire reaches, named after one unit by KiCad's netlist and another by its parity check.

    A pin shared by the units of a package (a common COM, a supply) left open is
    one single-pin net either way; only the unit in its generated name differs.
    """
    m = _UNCONNECTED.fullmatch(entry.get("description", "")) if entry.get("type") == "net_conflict" else None
    if not m:
        return False
    refs = entry.get("refs") or []
    return m.group(2) == m.group(4) and all(u.startswith(r) and m.group(3).startswith(r)
                                            for r in refs for u in (m.group(1),))


def _ref_key(ref: str):
    m = re.match(r"(\D*)(\d*)(.*)", ref)
    return (m.group(1), int(m.group(2) or 0), m.group(3))


def _drc(install, pcb: Path, out: Path) -> dict:
    """DRC counts by type; the full report stays beside the board."""
    try:
        res = cli.run_cli(install, ["pcb", "drc", "--format", "json", "--severity-all", "-o", str(out), str(pcb)],
                          timeout=900)
    except cli.CliError as exc:
        return {"error": str(exc)}
    if not out.is_file():
        return {"error": (res.get("stderr") or "no report")[-400:]}
    data = json.loads(out.read_text(encoding="utf-8"))
    counts: dict = defaultdict(int)
    for v in data.get("violations", []):
        counts[(v.get("severity"), v.get("type"))] += 1
    return {"report_file": str(out), "unconnected": len(data.get("unconnected_items", [])),
            "by_type": [{"severity": s, "type": t, "count": n}
                        for (s, t), n in sorted(counts.items(), key=lambda kv: -kv[1])]}


def _erc(install, root: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
        rpt = Path(tmp) / "erc.json"
        try:
            res = cli.run_cli(install, ["sch", "erc", "--format", "json", "--severity-all", "-o", str(rpt), str(root)],
                              timeout=300)
        except cli.CliError as exc:
            return {"error": str(exc)}
        if not rpt.is_file():
            return {"error": res.get("stderr", "")[:400]}
        data = json.loads(rpt.read_text(encoding="utf-8"))
    counts: dict = defaultdict(int)
    for sheet in data.get("sheets", []):
        for v in sheet.get("violations", []):
            counts[(v.get("severity"), v.get("type"))] += 1
    return {"by_type": [{"severity": s, "type": t, "count": n} for (s, t), n in sorted(counts.items(), key=lambda kv: -kv[1])]}



