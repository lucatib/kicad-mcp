"""Additional MCP operations, registered by server.py."""
import math
import tempfile
from pathlib import Path

from . import optimizer, access, part_match, pcb_file, parts
from .errors import KicadMcpError, ToolInputError
from .editor import SchematicEditor


def grid_axis(start, end, extents, spacing):
    """Fit rows or columns, keeping each symbol and its fields inside the sheet."""
    grid = 1.27
    first = math.ceil((start + extents[0][0] + grid) / grid)
    last = math.floor((end - extents[-1][1] - grid) / grid)
    minimum = [math.ceil((a[1] + b[0]) / grid) + 2 for a, b in zip(extents, extents[1:])]
    spare = last - first - sum(minimum)
    if spare < 0:
        return None
    positions = [first]
    for i, step in enumerate(minimum):
        extra = min(max(0, round(spacing/grid)-step), spare // (len(minimum)-i))
        positions.append(positions[-1] + step + extra)
        spare -= extra
    return [v*grid for v in positions]


def register(s):
    def tool(hint):
        def expose(fn):
            wrapped = s.mcp.tool(annotations=hint)(s.tool_result(fn))
            setattr(s, fn.__name__, wrapped)
            return wrapped
        return expose

    def optimize(board, iterations, place, nets, apply, fab, via_cost, fixes=False):
        if place and apply and access.POLICY.require_live_placement:
            raise ToolInputError("Live placement is required. Preview only.")
        return optimizer.optimize(s.install(), board, iterations, place, nets, apply, fab, via_cost, fixes)

    @tool(s.EDIT)
    def auto_design_optimize(board: str, iterations: int = 4, place: bool = True,
                             apply: bool = False, fab: str = "jlcpcb", via_cost: float = 0,
                             export: bool = False) -> dict:
        """Trial zone refill then placement/routing on saved project copies. Compare DRC/ERC/DFM,
        length, vias, per-via cost and HPWL. Close editors before apply. Export requires apply and clean checks.
        """
        if export and not apply:
            raise ToolInputError("Export requires apply=true.")
        result = optimize(board, iterations, place, None, apply, fab, via_cost)
        if export:
            best = result["best"]
            if not any("failure" in row for row in result["history"]) and best["schematic_checked"] and not any(
                    best[k] for k in (*optimizer.HARD, "warnings")):
                result["export"] = s.export_manufacturing(board, panel=False)
            else:
                result["export_skipped"] = "Review outstanding checks or missing schematic."
        return result

    @tool(s.EDIT)
    def auto_fix_drc(board: str, iterations: int = 3, apply: bool = False) -> dict:
        """Refill zones and reroute tracks on copies, for violations that come from copper: shorts, clearances,
        open connections. Publish only a DRC improvement, never waive violations. Returns at once, with the
        reason, when there are none or all are of another kind (silkscreen, courtyards, libraries)."""
        return optimize(board, iterations, False, None, apply, "jlcpcb", 0, True)

    @tool(s.EDIT)
    def optimize_routing(board: str, nets: list[str] | None = None, iterations: int = 4,
                         apply: bool = False) -> dict:
        """Reroute selected nets or all with varying via penalties and grid. First trial refills zones."""
        return optimize(board, iterations, False, nets, apply, "jlcpcb", 0)

    @tool(s.EDIT)
    def auto_fix_erc(schematic: str, unused: dict[str, list[str]] | None = None,
                     apply: bool = False) -> dict:
        """Run ERC. Trial no-connects only on intentionally unused pins e.g. {"U1":["5"]}.
        Save only if reported violations strictly decrease without new ones.
        """
        index = s.symbol_index(s._project_dir_of(schematic, None))
        with s.SCHEMATIC_EDIT_LOCK:
            return optimizer.repair(s.install(), index, schematic, unused or {}, apply)


    @tool(s.EDIT)
    def project_checkpoint(project: str, restore: str | None = None, listing: bool = False) -> dict:
        """Snapshot a project directory including local libraries and models. listing=true lists IDs.
        Restore by ID after closing editors. New files are retained. External libraries excluded.
        """
        with s.SCHEMATIC_EDIT_LOCK, pcb_file._LOCK:
            return optimizer.snapshot(project, restore, listing)

    @tool(s.EDIT)
    def auto_layout_schematic(path: str, columns: int = 4, spacing_mm: float = 45,
                              apply: bool = False, mode: str = "rails",
                              blocks: list[dict] | None = None) -> dict:
        """Arrange one sheet; KiCad checks netlist and ERC. Saves only with `apply`.

        mode: "rails" (to read a circuit: supplies up, ground down, rewired; supply labels become
        power symbols, so then update the board), or, moving the parts only, "grid" (by shared nets)
        and "functional" (power stages in rows), also for sheets with buses or sub-sheets; columns
        and spacing_mm are for these two. blocks (rails): [{"title", "parts": [refs or globs]}], a titled frame
        per function; other parts go to "Other parts".
        """
        if columns < 1 or not math.isfinite(spacing_mm) or spacing_mm <= 0:
            raise ToolInputError("Positive column count and spacing required.")
        if mode not in ("grid", "functional", "rails"):
            raise ToolInputError("Choose rails, functional or grid mode.")
        if blocks is not None and mode != "rails":
            raise ToolInputError('blocks needs mode="rails".')
        if mode == "rails":
            from . import rails
            with s.SCHEMATIC_EDIT_LOCK:
                check = rails.layout_and_verify(s.install(), s.symbol_index(s._project_dir_of(path, None)),
                                                path, dry_run=not apply, blocks=blocks)
            result = dict(moves=check.pop("moves"), verification=check, applied=bool(check.get("written")))
            if not check.get("verification", "").startswith("passed"):
                result["reason"] = check.get("verification") or check.get("message")
            return result
        data = circuit(path)
        symbols = [sym for sym in s.Schematic.load(path).symbols() if not sym.reference.startswith("#")]
        if not symbols:
            return dict(moves=[], applied=False, reason="No movable symbols on this sheet.")
        editor = SchematicEditor.load(path)
        left, top, right, bottom = editor.drawing_area()
        bottom = min(bottom, editor.title_block()[1])
        columns = min(columns, len(symbols))
        rows = math.ceil(len(symbols) / columns)
        sizes = {}
        editor._obstacles(s.symbol_index(s._project_dir_of(path, None)), symbol_extents=sizes)
        cells = []
        if mode == "functional":
            from .functional import functional_cells
            cells = list(functional_cells(symbols, data["nets"], columns))
            rows = max(r for r, _, _ in cells) + 1
            columns = max(c for _, c, _ in cells) + 1
        else:
            nets = {sym.reference: set() for sym in symbols}
            for net in data["nets"]:
                if 1 < len(net["nodes"]) <= 8:
                    for node in net["nodes"]:
                        if node["reference"] in nets:
                            nets[node["reference"]].add(net["name"])
            recent = set()
            while symbols:
                sym = max(symbols, key=lambda a: (len(nets[a.reference] & recent), len(nets[a.reference])))
                symbols.remove(sym)
                recent = nets[sym.reference]
                row, col = divmod(len(cells), columns)
                cells.append((row, col, sym))
        moves = []
        widths = [(0, 0)] * columns
        heights = [(0, 0)] * rows
        for row, col, sym in cells:
            l, t, r, b = sizes.get(sym.uuid, (2, 2, 2, 2))
            widths[col] = max(widths[col][0], l), max(widths[col][1], r)
            heights[row] = max(heights[row][0], t), max(heights[row][1], b)
            moves.append(dict(reference=sym.reference, unit=sym.unit))
        pitch = min(22, spacing_mm) if mode == "functional" else spacing_mm
        xs = grid_axis(left, right, widths, pitch)
        ys = grid_axis(top, bottom, heights, pitch)
        if not xs or not ys:
            return dict(moves=[], applied=False, reason=f"{columns} columns and {rows} rows cannot fit "
                        "inside the drawing area. Change columns or use larger paper.")
        for move, (row, col, _) in zip(moves, cells):
            move["to"] = [xs[col], ys[row]]
        from . import legibility, moves as moves_mod, rails
        index = s.symbol_index(s._project_dir_of(path, None))
        read = {}

        def finish(drawn):
            rails.clear_fields(drawn, index)
            read["legibility"] = legibility.review(drawn, index, max_items=20)

        before = legibility.review(editor, index)["totals"]
        with s.SCHEMATIC_EDIT_LOCK:
            try:
                check = moves_mod.move_and_verify(s.install(), index, path, moves, dry_run=not apply, finish=finish)
            except ToolInputError as exc:  # drawn wiring in the way
                check = {"error": "ToolInputError", "message": f"{exc} mode='rails' draws the wiring again instead."}
        check.update(legibility_before=before, **read)
        result = dict(moves=moves, verification=check, applied=bool(check.get("written")))
        if "error" in check or not check.get("verification", "").startswith("passed"):
            result["reason"] = check.get("verification") or check.get("message") or check.get("error")
        return result

    @tool(s.EDIT)
    def design_from_requirements(directory: str, name: str, components: list[dict],
                                 width_mm: float, height_mm: float, route: bool = False) -> dict:
        """Build a new project from component specs with lib_id, reference, footprint, assignments
        (pin to net), optional value and x/y. Optionally trial placement and routing. No overwrite.
        """
        if Path(name).name != name or name in {"", ".", ".."} or min(width_mm, height_mm) <= 0:
            raise ToolInputError("Use a simple project name and positive board dimensions.")
        if access.POLICY.require_live_placement and route:
            raise ToolInputError("Use live placement after project creation.")
        for ext in (".kicad_pro", ".kicad_pcb", ".kicad_sch"):
            target = Path(directory)/(name+ext)
            if target.exists() or target.is_symlink():
                raise ToolInputError("Choose a new project name.")
        if not components or any(not {"reference", "lib_id", "assignments", "footprint"} <= row.keys()
                                 for row in components):
            raise ToolInputError("Provide complete symbol, pin and footprint specifications.")
        root = Path(directory).resolve()
        root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            project = build_project(tmp, name, components, width_mm, height_mm, route)
            # Publish only the design and its undo history, never CLI scratch files.
            files = [Path(p) for p in project["files"]]
            files.extend(Path(tmp).glob(".*.checkpoints/*"))
            created, folders = [], []
            try:
                for source in files:
                    target = root / source.relative_to(tmp)
                    if target.parent.is_symlink():
                        raise ToolInputError("Refusing to publish through a linked folder.")
                    if not target.parent.exists():
                        target.parent.mkdir()
                        folders.append(target.parent)
                    with target.open("xb") as stream:
                        created.append(target)
                        stream.write(source.read_bytes())
            except Exception:
                for target in reversed(created):
                    target.unlink(missing_ok=True)
                for folder in folders:
                    folder.rmdir()
                raise

            def relocate(value):
                if isinstance(value, dict):
                    return {k: relocate(v) for k, v in value.items()}
                if isinstance(value, list):
                    return [relocate(v) for v in value]
                if isinstance(value, str) and value.startswith(tmp):
                    return str(root) + value[len(tmp):]
                return value

            return relocate(project)

    def build_project(directory, name, components, width_mm, height_mm, route):
        project = checked(s.create_project(directory, name, board_size=dict(width=width_mm, height=height_mm)))
        for part in components:
            spec = {k: v for k, v in part.items() if k in
                    {"lib_id", "reference", "value", "footprint", "assignments", "x", "y"}}
            added = checked(s.add_symbol_to_schematic(project["schematic"], **spec))
            if added.get("unmatched_assignments"):
                raise ToolInputError(f"Unknown pins on {part['reference']}: {added['unmatched_assignments']}")
        project["sync"] = checked(s.update_board_from_schematic(project["schematic"], project["board"]))
        sync = project["sync"]
        if sync["without_footprint"] or sync["unresolved"]:
            raise ToolInputError(f"Missing footprints: {sync['without_footprint'] + sync['unresolved']}")
        if route:
            project["optimization"] = checked(auto_design_optimize(project["board"], apply=True))
        return project

    def checked(data):
        if "error" in data:
            raise ToolInputError(str(data.get("message", data["error"])))
        return data

    def circuit(path):
        return checked(s._read_schematic_netlist(path, None))


    from . import engineering as eng

    from . import circuit as netlist, explain

    @tool(s.READ)
    def identify_circuit_blocks(path: str, variant: str | None = None) -> dict:
        """List the functional blocks of a design: each with its kind, parts, nets and computed values.

        `path` is the root .kicad_sch (the whole hierarchy is read). Kinds: regulator, protection,
        connector, microcontroller, interface, sensor, amplifier and other ICs, crystal, current
        sense, switch, led, divider, filter, pull-up, pull-down, series resistor, decoupling.
        explain_circuit gives the same blocks with supplies, buses and a written explanation.
        """
        out = explain.explain(netlist.load(s.install(), path, variant=variant))
        return {"blocks": out["blocks"], "unexplained": out["unexplained"], "notes": out["notes"]}

    @tool(s.READ)
    def explain_circuit(path: str, variant: str | None = None, brief: bool = False) -> dict:
        """Explain what a schematic does: its supplies, its functional blocks and its buses, from the wiring.

        `path` is the root .kicad_sch; every sheet of the hierarchy is read. Blocks are recognised by
        how parts are wired, not only by their names: regulators (input, output, inductor, feedback
        divider and its gain), crystals and load capacitors, current shunts and their amplifier,
        LEDs and their resistor and driver, transistor switches and what drives them, dividers
        (ratio, voltage), RC filters (cut-off), pull-ups, protection, decoupling, connectors, and
        each IC with its supplies and buses. `rails` lists each supply with its source, loads and
        decoupling; `buses` groups I2C, SPI, UART, CAN, USB, SWD... with their devices and pull-ups;
        `explanation` says it in sentences; `unexplained` lists parts no block took.
        Then circuit_around on a part or net shows its wiring in detail.

        `brief` gives only a short review instead: `function`, what the circuit is for, and `entries`
        (power supplies, amplifiers, inputs, outputs, isolation, motor driver, processor, memory,
        clock, buses, components...), counts and yes or no, "?" where the names do not tell.
        """
        loaded = netlist.load(s.install(), path, variant=variant)
        if brief:
            from . import project_report as reports  # noqa: PLC0415
            function, entries = reports.summarize(loaded)
            return {"source": loaded.source, "function": function, "entries": entries,
                    "notes": ["Inferred from part values, net names and wiring: check against the schematic."]}
        return explain.explain(loaded)

    @tool(s.READ)
    def validate_circuit(path: str, expected: dict[str, str] | None = None,
                         dc_limits: dict[str, list[float]] | None = None) -> dict:
        """Check pin-to-net assertions {"U1.1":"GND"} and optional SPICE .op limits {"/OUT":[3.1,3.5]}."""
        report = eng.inspect(circuit(path), expected or {})
        if dc_limits:
            simulation = checked(s.simulate_spice(path, ".op"))
            values = simulation.get("operating_point", {})
            report["dc"] = {}
            for name, (low, high) in dc_limits.items():
                value = values.get(name.lower())
                ok = value is not None and low <= value <= high
                report["dc"][name] = dict(volts=value, ok=ok)
                if not ok:
                    report["issues"].append(f"DC node {name} missing or outside {low} to {high} V")
        return report

    @tool(s.READ)
    def check_missing_components(path: str) -> dict:
        """Flag possible missing bypass capacitors and bus pull-ups for review."""
        return {"suspected": eng.inspect(circuit(path), {})["missing"]}

    @tool(s.READ)
    def suggest_improvements(path: str, board: str | None = None) -> dict:
        """Suggest topology and board improvements based on the saved design."""
        r = eng.inspect(circuit(path), {})
        tips = r["missing"] + r["issues"]
        if board:
            report = checked(s.compare_placement(board, []))["before"]
            tips += [f"Review overlap {a} / {b}" for a, b in report["collisions"]]
            tips += [f"Move {ref} inside usable area" for ref in report["outside_or_keepout"]]
        return {"suggestions": tips}

    @tool(s.READ)
    def generate_documentation(path: str) -> dict:
        """Generate Markdown with likely functions, BOM, wiring and unresolved design questions."""
        data = circuit(path)
        result = eng.inspect(data, {})
        lines = ["# " + Path(path).stem, "## Functional blocks"]
        lines += [f"- {b['reference']} — {b['kind']}" for b in result["blocks"]]
        lines.append("## Components")
        lines += [f"- {p['reference']} {p['value']} {p['footprint']}" for p in data["components"]]
        lines.append("## Wiring")
        for net in data["nets"]:
            lines.append("- "+net["name"]+" — "+", ".join(n["reference"]+"."+n["pin"] for n in net["nodes"]))
        lines.append("## Review")
        lines += ["- "+m for m in result["issues"]+result["missing"]]
        return {"markdown": "\n".join(lines)}

    @tool(s.OUTPUT)
    def catalog_circuits(directory: str, output: str | None = None, limit: int = 20,
                        refresh: bool = False) -> dict:
        """Create CATALOG.md and circuit_catalog.json in the selected directory.
        Recursively scan KiCad projects. Group candidates by function with values, net names,
        links to source projects and direct MCU pins. Independent of catalog_projects.
        Output overrides the Markdown path. The searchable JSON stays in directory.
        Process up to limit changed projects. Repeat with refresh=false until remaining is zero.
        Use refresh=true on the first call to rebuild everything."""
        from . import catalog
        return catalog.build(s.install(), directory, output, limit, refresh)

    @tool(s.READ)
    def search_circuit_catalog(directory: str, query: str = "", output_v: float | None = None,
                               limit: int = 10, block_id: str | None = None) -> dict:
        """Find circuit candidates by tags (ldo, switching, mosfet, optocoupler, optotriac, triac,
        transformer, pwm, adc_zener, multiplexer, bus) and observed output voltage. Pass block_id
        for all parts, pin nets, boundary and MCU pins. Verify ratings and firmware before reuse."""
        from . import catalog
        return catalog.find(directory, query, output_v, limit, block_id)

    @tool(s.OUTPUT)
    def reuse_circuit_block(directory: str, block_id: str, output_dir: str,
                            net_map: dict[str, str] | None = None) -> dict:
        """Rebuild a candidate in a new standalone KiCad draft with generic symbols.
        Map external nets to desired names. Inspect import_report.json for BOM and original footprints.
        A connectivity match does not establish electrical suitability."""
        from . import catalog
        return catalog.reuse(s.install(), directory, block_id, output_dir, net_map)


    @tool(s.EDIT)
    def add_catalog_block(directory: str, block_id: str, project: str,
                          net_map: dict[str, str] | None = None) -> dict:
        """Add a reviewed candidate as a new sheet of an existing KiCad project.
        Only explicitly mapped boundary nets are intended to join existing global labels.
        Other nets get unique names. Uses generic symbols. Review the returned BOM, pin
        mappings, ratings, net check and ERC before assigning footprints or using hardware."""
        from . import catalog
        return catalog.reuse(s.install(), directory, block_id, None, net_map, project=project)

    @tool(s.OUTPUT)
    def catalog_projects(directory: str, output: str | None = None, limit: int = 20,
                       refresh: bool = False) -> dict:
        """Write a Markdown resume of the KiCad projects in a folder: what each circuit
        is for and has (supplies, amplifiers, inputs, outputs, isolation, motor driver, processor, memory, clock...),
        an isometric 3D picture of its board (without a board, a thumbnail of the schematic's fullest
        page) and a link that opens it in KiCad.

        `directory` is searched with its subfolders for .kicad_pro files (or is one .kicad_pro);
        every project gets a section of the same file, in English. `output` is a .md path, by default
        REPORT.md in the folder; pictures go to report_images beside it. Running it again adds new
        projects, redoes those whose schematic or board changed (`refresh`: all of them), drops the
        sections of deleted ones and keeps text written outside the sections. At most `limit`
        projects are done per call: while `remaining` is not 0, call it again. `problems` lists what
        could not be rendered or read. "In production" comes from the project's PRODUCTION text
        variable ("?" without it); PANEL overrides the panel found in the folder.
        For one circuit in depth use explain_circuit.
        """
        from . import project_report as reports  # noqa: PLC0415
        return reports.report(s.install(), directory, output, limit, refresh)

    @tool(s.READ)
    def calculate_component_values(kind: str, values: dict[str, float]) -> dict:
        """SI units. divider(vin,vout,r_bottom), pullup(vcc,vol,sink_a,rise_s,c_f),
        filter(hz,c_f) first order or rc(tau_s,c_f)."""
        return eng.calculate(kind, values)

    @tool(s.READ)
    def power_budget(rails: list[dict]) -> dict:
        """Each independent load rail has net, voltage_v, capacity_a, loads_a by reference, margin fraction (0.2)."""
        return eng.budget(rails)

    @tool(s.READ)
    def check_voltage_compatibility(links: list[dict]) -> dict:
        """Per net compare voh_min, vol_max, drive_min, drive_max with vih_min, vil_max, abs_min, abs_max in V."""
        return eng.voltage(links)

    @tool(s.READ_WEB)
    def find_equivalent_parts(query: str, package: str, requirements: dict, provider: str = "lcsc",
                              limit: int = 20) -> dict:
        """Search in-stock alternatives in `package` that meet every requirement, exact or a range.

        `requirements` maps a field to an exact value ({"type": "N-Channel"}) or to a range:
        {"voltage": {"min": "40V"}, "rds_on": {"max": "5mΩ", "at": "10V"}, "qg": {"max": "30nC"},
        "stock": {"min": 1000}, "price": {"max": 0.5, "qty": 100}}. Values take units and prefixes
        (m is milli, M mega); a plain number is in base units (V, A, Ω, F, C, H). Fields: stock,
        price, voltage, current, rds_on, qg, vgs, vgs_th, ciss, coss, crss, power, resistance,
        capacitance, inductance, dcr, isat, esr, tolerance, or a spec's own name as get_part_offers
        lists it in `specs`. `at` picks the condition of a value listed for several.
        `candidates` meet everything; `unknown` parts fail nothing but miss a value or list it
        unclearly (`unknown` names it): never take them for matches. LCSC parts are judged on
        LCSC's own stock, prices and specs, one request each; `limit` parts are checked.
        `package` is the distributor's exact name. Verify pinouts and ratings in the datasheet."""
        from concurrent.futures import ThreadPoolExecutor

        wanted = part_match.read_requirements({**requirements, "package": package})
        found = parts.search(query, package=package, provider=provider, in_stock=True, limit=limit)
        rows = found["parts"]

        def judged(row):
            on_row = all(not want.is_range and row.get(name) not in (None, "") for name, want in wanted.items())
            if row.get("provider") == "lcsc" and not on_row:
                try:
                    row = {**row, **parts.lcsc_part(row["part_number"])}
                except KicadMcpError as exc:
                    return row, "unknown", {"unknown": {name: f"details not read: {exc.message}" for name in requirements}}
            return (row, *part_match.judge(row, wanted))

        with ThreadPoolExecutor(6) as pool:
            results = list(pool.map(judged, rows))
        return {"candidates": [{**p, "meets": c["values"]} for p, verdict, c in results if verdict == "match"],
                "unknown": [{**p, "unknown": c["unknown"]} for p, verdict, c in results if verdict == "unknown"],
                "checked": len(rows), "rejected": sum(verdict == "differs" for _, verdict, _ in results),
                "requirements": {name: str(want) for name, want in wanted.items()},
                "requires_datasheet_review": True}


    from . import pcb_engineering as pe

    @tool(s.EDIT)
    def route_differential_pair(board: str, positive: str, negative: str, width_mm: float, gap_mm: float,
                                layer: str = "F.Cu", centerline: list[list[float]] | None = None,
                                apply: bool = False) -> dict:
        """Route matched offset traces along a guide or between two pad pairs on one layer. DRC gates apply."""
        return pe.edit(s.install(), board, apply, lambda p: pe.route_pair(
            p, positive, negative, layer, width_mm, gap_mm, centerline))

    @tool(s.EDIT)
    def via_stitching(board: str, ground: str = "GND", pitch_mm: float = 5, diameter_mm: float | None = None,
                      drill_mm: float | None = None, apply: bool = False) -> dict:
        """Grid vias in overlapping saved ground fills. Preview or apply after DRC."""
        return pe.edit(s.install(), board, apply, lambda p: pe.holes(p, ground, pitch_mm, diameter_mm, drill_mm))

    @tool(s.EDIT)
    def via_fencing(board: str, points: list[list[float]], pitch_mm: float, offset_mm: float = 0,
                    ground: str = "GND", diameter_mm: float | None = None, drill_mm: float | None = None,
                    apply: bool = False) -> dict:
        """Place a ground via fence along a polyline with signed offset in shared F/B fill."""
        return pe.edit(s.install(), board, apply, lambda p: pe.holes(
            p, ground, pitch_mm, diameter_mm, drill_mm, points, offset_mm))

    @tool(s.EDIT)
    def optimize_ground_plane(board: str, ground: str = "GND", layers: list[str] | None = None,
                              stitch_pitch_mm: float | None = None, apply: bool = False) -> dict:
        """Add missing ground pours, remove isolated new islands, refill and optionally stitch."""
        return pe.edit(s.install(), board, apply, lambda p: pe.ground(
            p, ground, layers or ["F.Cu", "B.Cu"], stitch_pitch_mm))

    @tool(s.EDIT)
    def place_bottom_test_points(board: str, nets: list[str] | None = None,
                                 diameter_mm: float = 1.0, pitch_mm: float = 2.54,
                                 edge_mm: float = 3.0, component_gap_mm: float = 5.0,
                                 clearance_mm: float = .2, allow_vias: bool = False,
                                 apply: bool = False, flying_probe: bool = True,
                                 allow_top: bool = False, probe_gap_mm: float = 1.0,
                                 probe_edge_mm: float = 1.0, probe_pitch_mm: float = 1.27) -> dict:
        """Prefer bottom bed-of-nails, then bottom flying probes, then top recommendations.

        Reuse bottom TP pads, sample tracks and filled zones, optionally fan front tracks
        out through vias. Diameters 1, 1.5, 2, 2.5, 3 or 4 mm. XY in KiCad board coordinates.
        Set allow_top=true to include top placements only for remaining nets. Disable
        flying_probe for strict fixture pitch below. Preview by default. Apply only
        complete plans after DRC. Review fixture dimensions
        and signal integrity before enabling vias. No IPC certification.
        """
        from . import fixture
        return pe.edit(s.install(), board, apply, lambda path: fixture.place(
            s.install(), path, nets, diameter_mm, pitch_mm, edge_mm, component_gap_mm,
            clearance_mm, allow_vias, flying_probe, allow_top, probe_gap_mm,
            probe_edge_mm, probe_pitch_mm))

    @tool(s.EDIT)
    def generate_test_points(board: str, sites: list[dict] | None = None,
                             nets: list[str] | None = None, lib_id: str = "TestPoint:TestPoint_Pad_D1.0mm",
                             apply: bool = False) -> dict:
        """Place test pads on long front tracks for nets or supply sites {reference,net,x,y}. DRC gates apply."""
        if not sites and not nets:
            raise ToolInputError("Specify sites or routed nets.")
        return pe.edit(s.install(), board, apply, lambda p: pe.test_points(
            s.install(), p, sites or pe.test_sites(p, nets), lib_id))

    @tool(s.READ)
    def check_emi_emc(board: str, nets: list[str], reference_layer: str, ground: str = "GND",
                      max_length_mm: float = 50, max_vias: int = 2) -> dict:
        """Screen return-plane interruptions, long traces and layer changes. No compliance determination."""
        from . import layout_review as lr
        result = lr.returns(board, nets, reference_layer, ground)
        with pcb_file._LOCK:
            api, pcb = pcb_file._pcbnew(), pcb_file.load(board)
            flagged = []
            for n in nets:
                items = [t for t in pcb.GetTracks() if t.GetNetname() == n]
                length = sum(t.GetLength()/1e6 for t in items if not isinstance(t, api.PCB_VIA))
                vias = sum(isinstance(t, api.PCB_VIA) for t in items)
                if vias > max_vias or length > max_length_mm:
                    flagged.append(dict(net=n, vias=vias, length_mm=length))
        return dict(return_paths=result, flagged=flagged)

    @tool(s.READ)
    def check_creepage_clearance(board: str, net_a: str, net_b: str, clearance_mm: float,
                                 creepage_mm: float, layer: str = "F.Cu") -> dict:
        """Same-face planar screening against supplied distances. No safety certification."""
        return pe.clearance(board, net_a, net_b, layer, clearance_mm, creepage_mm)

    @tool(s.READ)
    def thermal_map(board: str, watts: dict[str, float], ambient_c: float = 25,
                    cell_mm: float = 3, sheet_w_k: float = .01, convection_w_m2k: float = 10) -> dict:
        """Steady 2D homogeneous PCB mesh from watts per reference. Both faces convect. Estimate only."""
        return pe.thermal(board, watts, ambient_c, cell_mm, sheet_w_k, convection_w_m2k)


    from . import mechanical

    @tool(s.READ)
    def import_step_enclosure(path: str, offset_mm: list[float] | None = None) -> dict:
        """Load a STEP housing in memory in KiCad export coordinates and return its translated bounds."""
        _, box = mechanical.read(path, offset_mm or [0, 0, 0])
        return {"bounds_mm": box.Get(), "source": path}

    @tool(s.READ)
    def check_3d_collisions(board: str, references: list[str] | None = None, path: str | None = None,
                            offset_mm: list[float] | None = None) -> dict:
        """Intersect component STEP solids and optionally a housing (path, translation in mm).
        One export per component. Check missing models before interpreting results.
        """
        return mechanical.check(s.install(), board, references, path, offset_mm or [0, 0, 0])

    @tool(s.READ)
    def verify_panel_package(board: str, path: str) -> dict:
        """Compare panel PCB and fabrication ZIP panel/gerber files including V-score comments."""
        return s.readback.verify(s.install(), board, path, None, panel=True)
