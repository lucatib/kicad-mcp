"""import_orcad: an OrCAD Capture .DSN to a KiCad project, checked against Capture's own connectivity.

Capture stores, for every placed pin, the id of the wire it is attached to,
and for every wire the id of its net; named nets carry their names. That is a
netlist independent of geometry. After writing the project, KiCad's own
netlist (kicad-cli) is compared with it pin by pin, so `aligned` says the
drawing KiCad reads connects exactly what Capture connected.
"""

from __future__ import annotations

import json
import re

import tempfile
from collections import defaultdict
from pathlib import Path

from .. import cli, sexpr
from ..errors import ToolInputError
from ..sexpr import make
from . import dsn
from .footprints import map_footprint
from .to_kicad import SheetWriter, SymbolLibrary, is_global_power, uid

CAP = 50


def _page_file(index: int, page: dsn.Page) -> str:
    name = re.sub(r"[^A-Za-z0-9_\-]+", "_", page.name).strip("_") or f"page{index}"
    return f"{name}.kicad_sch"


def _global_names(design: dsn.Design) -> set[str]:
    pages_of: dict[str, set[int]] = defaultdict(set)
    names = set()
    for i, p in enumerate(design.pages):
        for w in p.wires:
            for a in w.aliases:
                pages_of[a[0]].add(i)
        for g in p.ports + p.offpage:
            names.add(g.name)
        for g in p.globals:
            names.add(g.name)
    names |= {n for n, s in pages_of.items() if len(s) > 1}
    return names


def _pin_number(design: dsn.Design, inst: dsn.Instance, idx: int) -> str:
    pkg = design.package(inst.package, inst.library) if inst.package else None
    part = design.part(inst.symbol, inst.library)
    if pkg and pkg.devices:
        dev = pkg.devices[min(max(inst.unit, 1), len(pkg.devices)) - 1]
        if 0 < idx <= len(dev.pins) and dev.pins[idx - 1]:
            return dev.pins[idx - 1]
    pin = next((p for p in part.pins if p.index == idx), None) if part else None
    if pin is not None and (not pkg or len(pkg.devices) <= 1) and pin.name:
        return pin.name
    return str(idx)


def orcad_netlist(design: dsn.Design) -> dict[str, set[tuple[str, str]]]:
    """Capture's connectivity from its stored ids: net -> {(reference, pin number)}.

    Wires carry a net id; pins the id of the wire they sit on. Nets with a name
    join across pages (Capture's flat schematic folder); unnamed ones stay on
    their page. Pins no wire touches but that meet another pin or a global's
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
    for pi, page in enumerate(design.pages):
        wire_net = {w.id: w.net for w in page.wires}
        for w in page.wires:
            key = ("net", pi, w.net)
            find(key)
            for name in page.nets.get(w.net, []):
                union(key, ("name", name))
            for a in w.aliases:
                union(key, ("name", a[0]))
        loose: dict[tuple[int, int], list] = defaultdict(list)
        for inst in page.instances:
            part = design.part(inst.symbol, inst.library)
            hidden = {p.index: p.name for p in part.pins if is_global_power(p)} if part else {}
            for idx, px, py, wire in inst.pins:
                pin = (inst.reference, _pin_number(design, inst, idx))
                find(("pin",) + pin)
                if idx in hidden:
                    union(("pin",) + pin, ("name", hidden[idx]))
                pins_at[("pin",) + pin] = True
                if wire and wire in wire_net:
                    union(("pin",) + pin, ("net", pi, wire_net[wire]))
                loose[(px, py)].append(("pin",) + pin)
        for w in page.wires:
            for end in ((w.x1, w.y1), (w.x2, w.y2)):
                if end in loose:
                    loose[end].append(("net", pi, w.net))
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
            loose[at].append(("name", g.name))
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
            names[root] = key[1]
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
    for ref, items in copies.items():
        if len(items) < 2:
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
            named = name and not name.startswith("~")
            if not named:
                name = f"{ref}_{num}"
            pages = {u[0] for u in uses}
            for pi, px, py, d, wired in uses:
                if wired and named:
                    continue
                out[pi].append((px, py, d[0], d[1], name, len(pages) > 1 or named))
    return out


def compare(orcad: dict[str, set], kicad: dict[str, set]) -> dict:
    """Pin-level comparison of two netlists (by membership, not by name)."""
    k_of = {}
    for n, pins in kicad.items():
        for p in pins:
            k_of[p] = n
    issues = []
    matched = 0
    for name, pins in sorted(orcad.items()):
        if len(pins) < 2:
            continue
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
    multi = sum(1 for p in orcad.values() if len(p) >= 2)
    return {"orcad_nets": multi, "matched": matched, "mismatches": len(issues), "issues": issues}


def _project_json(name: str) -> str:
    return json.dumps({"meta": {"filename": f"{name}.kicad_pro", "version": 3},
                       "schematic": {"legacy_lib_dir": "", "legacy_lib_list": []},
                       "sheets": [], "text_variables": {}}, indent=2) + "\n"


def convert(install, source: str | Path, output_dir: str | Path | None = None, project_name: str | None = None,
            overwrite: bool = False) -> dict:
    src = Path(source).expanduser()
    if src.is_dir():
        found = sorted(p for p in src.iterdir() if p.suffix.lower() == ".dsn" and p.is_file())
        if not found:
            raise ToolInputError(f"No .DSN design in {src}.", remedy="Pass the Capture .DSN file itself.")
        if len(found) > 1:
            raise ToolInputError("More than one .DSN in the folder: " + ", ".join(p.name for p in found),
                                 remedy="Pass the one to import.")
        src = found[0]
    design = dsn.read(src)
    name = re.sub(r"[^A-Za-z0-9_\-.]+", "_", project_name or src.stem).strip("_") or "orcad"
    out = Path(output_dir).expanduser() if output_dir else src.parent / f"{name}_kicad"
    if out.exists() and any(out.iterdir()) and not overwrite:
        raise ToolInputError(f"{out} is not empty.", remedy="Pass overwrite=True, or another output_dir.")
    out.mkdir(parents=True, exist_ok=True)
    version = cli.schematic_format_version(install)

    lib = SymbolLibrary(design, name)
    fps: dict[str, tuple[str, str]] = {}
    unmapped: dict[str, int] = defaultdict(int)
    for page in design.pages:
        for inst in page.instances:
            pkg = design.package(inst.package, inst.library)
            orc_fp = inst.props.get("PCB Footprint", "") or (pkg.footprint if pkg else "")
            key = orc_fp + "|" + inst.package
            if key not in fps:
                fps[key] = map_footprint(orc_fp, inst.package)
            if not fps[key][0]:
                unmapped[orc_fp or "(none)"] += 1
    root_uuid = uid("root", name)
    orc_nets = orcad_netlist(design)
    writer = SheetWriter(design, lib, name, root_uuid, version, _global_names(design), fps,
                         shared_pin_labels(design, orc_nets))
    files = []
    sheet_nodes = []
    for i, page in enumerate(design.pages):
        fname = _page_file(i, page)
        sheet_uuid = uid("sheet", name, page.name)
        doc = writer.page_doc(page, i, sheet_uuid)
        (out / fname).write_text(sexpr.dumps(doc), encoding="utf-8")
        files.append(fname)
        col, row = i % 4, i // 4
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
    try:
        kicad_nets = schematic_pin_nets(install, root_file)
        check = compare(orc_nets, kicad_nets)
    except cli.CliError as exc:
        check = {"error": str(exc)}
    erc = _erc(install, root_file)

    parts = sum(len(p.instances) for p in design.pages)
    refs = {i.reference for p in design.pages for i in p.instances}
    report = {
        "source": str(src),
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
                                 if fps.get((i.props.get("PCB Footprint", "") or "") + "|" + i.package, ("",))[0]),
        "footprints_unmapped": dict(sorted(unmapped.items(), key=lambda kv: -kv[1])),
        "aligned": bool(check.get("mismatches") == 0 and "error" not in check),
        "netlist_check": {**check, "issues": check.get("issues", [])[:CAP]},
        "erc": erc,
        "reader_warnings": design.warnings[:CAP],
        "notes": [dict(kind=k, items=sorted(set(v))[:CAP]) for k, v in writer.report.items()],
    }
    (out / "import_report.json").write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    report["report_file"] = str(out / "import_report.json")
    return report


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



