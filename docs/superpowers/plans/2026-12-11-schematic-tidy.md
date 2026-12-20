# Schematic tidy tools Implementation Plan

## Verification · 2026-12-20

[x] records the delivered outcome or current equivalent. [-] marks an
obsolete intermediate step. Original instructions below are historical.
No original red test runs or exact commit sequence are asserted.

Tasks 1–7 landed in f47feb4, c9d250a, eaa1cc0, a9adc0d, d037d55,
0586f80 and 6846f5a. See tidy.py, tidy_view.py, wiring.py, moves.py,
server.py, README and tests/test_{tidy,redraw,moves,tool_annotations}.py.

Added test_junction_is_not_a_crossing and test_swap_two_units_in_one_call.
The latter uses two ECC83 units with independent labelled pins and checks
both positions and netlist after writing. The proposed amplikt88 swap
would put an anode on the other net's branch. The existing
test_swap_onto_a_branch_point_of_another_net_is_refused checks refusal
and unchanged bytes for that case. The expected success below applies
only to the independent units.

Full run started at 142d2cf before the three new tests were collected.
`pytest -n 4 -m "" -q -rs` included slow tests, with 1,353 passed and
56 skipped outside these five plans. A separate run on the updated
checkout (1b98879) passed all five TestVerifiedTool cases and all
three new tests.

**Goal:** Three schematic tools — `schematic_audit`, `redraw_nets`, `move_symbols` — that find and fix ugly spots on a drawn sheet without changing its connectivity or its overall layout.

**Architecture:** A new `tidy.py` holds the sheet geometry model (wires with their nets, crossings, per-net drawing) and the audit. `redraw_nets` extends `wiring.py` (it is `route_nets` on an already-drawn net). `move_symbols` lives in `moves.py` and reuses `wiring`'s grid, `router.route_islands` and the verification. Pictures are drawn with Pillow from the sheet geometry, as `pcb_view.py` does for boards. All writes go through one shared verify-and-write step (netlist identical, ERC not higher, file unchanged on disk).

**Tech Stack:** Python 3.11, the repo's `sexpr` S-expression tree, kicad-cli (netlist, ERC), Pillow, pytest with xdist.

**Spec:** `docs/superpowers/specs/2026-12-11-schematic-tidy-design.md`

## Global Constraints

- File-based only: KiCad 10 has no schematic IPC API.
- Every write: kicad-cli netlist identical (same nets, names, pins), ERC violation count not higher, file unchanged on disk since it was read; otherwise nothing is written. `dry_run` does everything but write.
- One sheet per call. Coordinates in mm; moves snapped to the 1.27 mm grid (`generator.GRID`).
- Connectivity rule (as `route_nets`): a wire end, pin, label or junction lying on a wire joins it; a plain crossing does not.
- Audit default thresholds: detour above 1.5, single run over 50 mm, label join within 40 mm.
- Wiring the operation did not touch stays byte-for-byte the same.
- Power nets (reached by a power symbol) are never redrawn; a moved pin cut from one gets a new power symbol of the same lib_id.
- Tool annotations: `schematic_audit` READ; `redraw_nets` and `move_symbols` EDIT.
- Tests: run only the task's test files plus `tests/test_wiring.py tests/test_router.py`; the full suite once, in the last task.

## Review Focus

1. A moved part whose pin lands exactly on another net's wire interior or pin: must be refused, file untouched (Task 5 test `test_landing_on_other_net_is_refused`).
2. A net named by a global label, cut by a move with no clear path back: the fallback must be a global label (a local label of the same name would not join it) (Task 6 test `test_global_net_fallback_is_a_global_label`).
3. A sheet open and saved in Eeschema while a tool runs: refused with the "changed on disk" error, nothing written (Task 3 test `test_file_changed_meanwhile_is_refused`).
4. `redraw_nets` asked for a power net or a net not on the sheet: reported as skipped with the reason, no write (Task 3 test `test_power_and_unknown_nets_are_skipped`).
5. Two units of one part swapped in one call (V2A/V2B): verified as one change, both connections intact (Task 6 test `test_swap_two_units_in_one_call`).

---

## File Structure

- Create `src/kicad_mcp/tidy.py` — `SheetGeometry` (wires, nets, connection points from the tree plus kicad-cli netlist), `audit()`.
- Create `src/kicad_mcp/tidy_view.py` — `sheet_image()` PNG of a box of the sheet with marks.
- Modify `src/kicad_mcp/wiring.py` — extract `verify_and_write()` from `route_and_verify`; add `redraw_nets()` and `redraw_and_verify()`.
- Create `src/kicad_mcp/moves.py` — `plan_moves()`, `apply_moves()`, `move_and_verify()`.
- Modify `src/kicad_mcp/server.py` — register the three tools.
- Tests: `tests/test_tidy.py`, `tests/test_redraw.py`, `tests/test_moves.py`; fixture folder `tests/fixtures/amplikt88/` (copy of amplikt88 at commit 3053876: `amplikt88.kicad_sch`, `power.kicad_sch`, `amplikt88.kicad_pro`, `amplikt88.kicad_sym`, `sym-lib-table`).

---

### Task 1: Sheet geometry and audit

**Files:**
- Create: `src/kicad_mcp/tidy.py`
- Create: `tests/fixtures/amplikt88/*` (files listed above, from `git -C C:/Workspace/amplikt88 show 3053876:<file>`)
- Test: `tests/test_tidy.py`

**Interfaces:**
- Consumes: `SchematicEditor`, `SymbolIndex`, `cli.export_netlist`, `cli.parse_kicadxml_netlist`, `editor._wire_ends`, `editor._on_segment`, `editor._placed_unit`.
- Produces:
  - `Wire = dataclass(node: SExpr, a: Point, b: Point, net: str | None)`
  - `class SheetGeometry` with `wires: list[Wire]`, `net_points: dict[str, set[Point]]` (pins, labels, power-symbol pins per net), `pins: dict[tuple[str, str], tuple[Point, Dir]]` (ref, pin → point, outward), `power_nets: set[str]`, `global_nets: set[str]`; `SheetGeometry.load(editor, index, netlist) -> SheetGeometry`.
  - `audit(geom: SheetGeometry, region: tuple[float,float,float,float] | None = None, max_items: int = 50, detour: float = 1.5, long_run: float = 50.0, label_reach: float = 40.0) -> dict` with keys `totals` (`crossings`, `wire_length_mm`, `local_labels`, `label_joined_nets`), `crossings` (`[{nets: [a, b], at: [x, y]}]`), `long_wires` (`[{net, length_mm, tree_mm, detour, runs}]`), `label_joins` (`[{net, labels, reach_mm}]`), `far_parts` (`[{reference, distance_mm}]`).

- [x] **Step 1: Write tests** (generated sheets as in `test_wiring.py`, reuse its `sch`/`_place`/`_label` helpers by importing them)

```python
def test_crossing_of_two_nets_is_counted(install, index, sch): ...
    # draw net A horizontal and net B vertical crossing at an interior point, no junction
    assert res["totals"]["crossings"] == 1 and set(res["crossings"][0]["nets"]) == {"/A", "/B"}
def test_junction_is_not_a_crossing(...): assert res["totals"]["crossings"] == 0
def test_detour_is_reported(...):  # 2-pin net drawn as a U three times its span
    assert res["long_wires"][0]["net"] == "/D" and res["long_wires"][0]["detour"] > 1.5
def test_label_join_within_reach(...): assert [j["net"] for j in res["label_joins"]] == ["/L"]
def test_far_part_ranks_first(...): assert res["far_parts"][0]["reference"] == "R9"
def test_amplikt88_driver(install, index, amplikt88):
    res = tidy.audit(geom, region=(160, 90, 240, 145))
    assert any(set(c["nets"]) == {"/LTP_A1", "/LTP_K"} for c in res["crossings"])
    assert "/LTP_K" in [j["net"] for j in res["label_joins"]]
```

- [-] **Step 2: Run** `.venv/Scripts/python.exe -m pytest tests/test_tidy.py -q` — Expected: FAIL (`tidy` has no `audit`).
- [x] **Step 3: Implement `SheetGeometry.load` and `audit` in `src/kicad_mcp/tidy.py`.** Net of each wire: flood from netlist pin points through wires by the connectivity rule (same as `wiring._collect_drawn`'s flood; move that flood into `tidy.flood(points, wires, junctions) -> list[wire]` and make `wiring` call it). `tree_mm` = rectilinear MST length over the net's connection points (Prim on Manhattan distance). Crossing = interior point of two orthogonal wires of different nets with no junction there.
- [x] **Step 4: Run** the same command plus `tests/test_wiring.py tests/test_router.py` — Expected: PASS.
- [x] **Step 5: Commit** `git add src/kicad_mcp/tidy.py src/kicad_mcp/wiring.py tests/test_tidy.py tests/fixtures/amplikt88 && git commit -m "tidy: sheet geometry and audit"`

### Task 2: Sheet picture and the schematic_audit tool

**Files:**
- Create: `src/kicad_mcp/tidy_view.py`
- Modify: `src/kicad_mcp/server.py` (after `route_nets`)
- Test: `tests/test_tidy.py`

**Interfaces:**
- Consumes: `SheetGeometry`, `audit()` (Task 1); `editor._placed_unit`, `editor._local_points`, `editor._bounds` for symbol bodies.
- Produces: `sheet_image(geom, editor, index, box: tuple[float,float,float,float] | None, marks: list[dict]) -> bytes` (PNG; marks `{"at": [x,y], "kind": "crossing"}` drawn as red circles, `{"runs": [[a,b],...], "kind": "long"}` drawn in orange); MCP tool `schematic_audit(path, region=None, max_items=50, picture=True, project_dir=None)` returning `[dict, Image]` (or the dict alone when `picture=False`).

- [x] **Step 1: Write tests**

```python
def test_picture_is_a_png_of_the_region(...):
    png = tidy_view.sheet_image(geom, editor, index, (160, 90, 240, 145), marks)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    assert Image.open(BytesIO(png)).size[0] >= 400
def test_tool_reads_and_never_writes(amplikt88):
    before = (amplikt88 / "amplikt88.kicad_sch").read_bytes()
    out = server.schematic_audit(str(amplikt88 / "amplikt88.kicad_sch"), region=[160, 90, 240, 145])
    assert out[0]["totals"]["crossings"] >= 1
    assert (amplikt88 / "amplikt88.kicad_sch").read_bytes() == before
```

- [-] **Step 2: Run** `pytest tests/test_tidy.py tests/test_tool_annotations.py -q` — Expected: FAIL.
- [x] **Step 3: Implement** `sheet_image` with Pillow (wires grey, symbol bodies as outlines, labels as text, marks on top; 10 px/mm, region padded 5 mm) and register `schematic_audit` with `@mcp.tool(annotations=READ)` `@tool_result`, returning `Image(data=png, format="png")` as `view_pcb_net` does.
- [x] **Step 4: Run** the same command — Expected: PASS.
- [x] **Step 5: Commit** `git commit -m "schematic_audit tool with picture"`

### Task 3: Shared verification and redraw_nets

**Files:**
- Modify: `src/kicad_mcp/wiring.py`, `src/kicad_mcp/server.py`
- Test: `tests/test_redraw.py`

**Interfaces:**
- Consumes: `wiring._grid`, `route_tree`, `segments`, `_label_spot`, `_apply`; `tidy.SheetGeometry`, `tidy.audit` (totals before/after).
- Produces:
  - `verify_and_write(install, path: Path, editor, original_text: str, net_before: dict, result: dict, dry_run: bool) -> dict` — the tail of today's `route_and_verify` (netlist diff, ERC compare, on-disk check, save); `route_and_verify` calls it.
  - `redraw_nets(editor, index, netlist, nets: list[str], bend_cost=5) -> dict` (`routed`/`unrouted`/`skipped` as `route_nets`).
  - `redraw_and_verify(install, index, path, nets, dry_run=False) -> dict` adding `audit_before`/`audit_after` (totals).
  - MCP tool `redraw_nets(path, nets, dry_run=False, picture=True, project_dir=None)`, `@mcp.tool(annotations=EDIT)` `@schematic_edit` `@tool_result`; with `picture`, before/after PNGs of the box around the net(s).

- [x] **Step 1: Write tests**

```python
def test_detour_is_shortened_and_others_untouched(install, index, sch):
    other = _wires_of(sch, "/OTHER")
    res = wiring.redraw_and_verify(install, index, sch, ["D"])
    assert res["written"] and res["audit_after"]["wire_length_mm"] < res["audit_before"]["wire_length_mm"]
    assert _wires_of(sch, "/OTHER") == other
    assert len(_labels(sch, "D")) == 1
def test_power_and_unknown_nets_are_skipped(...):
    res = wiring.redraw_and_verify(install, index, sch, ["GND", "NOPE"])
    assert {s["net"] for s in res["skipped"]} == {"GND", "NOPE"} and not res["written"]
def test_file_changed_meanwhile_is_refused(..., monkeypatch):
    # monkeypatch wiring.redraw_nets to touch the file on disk during the run
    with pytest.raises(ToolInputError): wiring.redraw_and_verify(...)
def test_amplikt88_ltp_a1_loses_its_crossing(install, index, amplikt88):
    res = wiring.redraw_and_verify(install, index, amplikt88 / "amplikt88.kicad_sch", ["LTP_A1"], dry_run=True)
    assert res["verification"].startswith("passed")
    assert res["audit_after"]["crossings"] <= res["audit_before"]["crossings"]
```

- [-] **Step 2: Run** `pytest tests/test_redraw.py tests/test_wiring.py -q` — Expected: FAIL.
- [x] **Step 3: Implement.** A net qualifies if it is in the netlist under `/NAME`, has no power symbol, and every pin is on this sheet. Remove its wires (from `tidy.SheetGeometry`), its junctions, and its local labels except the first in file order; keep global/hierarchical labels and treat their anchor points as extra pins of the tree (enterable from any side). Route with `route_tree`; re-place the kept local label with `_label_spot` (or none if the net has a global label).
- [x] **Step 4: Run** the same command — Expected: PASS.
- [x] **Step 5: Commit** `git commit -m "redraw_nets: redraw a drawn net, shared verify step"`

### Task 4: Move planning — carried and broken wiring

**Files:**
- Create: `src/kicad_mcp/moves.py`
- Test: `tests/test_moves.py`

**Interfaces:**
- Consumes: `SheetGeometry` (Task 1), `editor._Layout` for what connects where.
- Produces:
  - `Move = dataclass(reference: str, unit: int | None, to: Point | None, by: Point | None, angle: float | None, mirror: str | None)`; `Move.from_dict(d) -> Move` (exactly one of `to`/`by`; `mirror` in `{"x","y",None}`; else `ToolInputError`).
  - `Plan = dataclass(symbols: list[SExpr], carried: list[SExpr], broken: list[Cut])`, `Cut = dataclass(net: str, pin: tuple[str, str], removed: list[SExpr], island_point: Point)` — `island_point` is where the cut run met the rest of the drawing.
  - `plan_moves(editor, index, geom, moves: list[Move]) -> Plan`.

- [x] **Step 1: Write tests**

```python
def test_gnd_symbol_on_a_moved_foot_is_carried(...):
    plan = moves.plan_moves(editor, index, geom, [Move("R1", None, None, (10.16, 0), None, None)])
    assert any(_is_power(n) for n in plan.carried) and plan.broken == []
def test_wire_between_two_moved_parts_is_carried(...): assert plan.broken == []
def test_wire_into_a_drawn_bus_is_cut_at_the_branch(...):
    cut, = plan.broken
    assert cut.net == "/BUS" and cut.island_point == branch_point
def test_bad_move_spec_is_refused(): with pytest.raises(ToolInputError): Move.from_dict({"reference": "R1"})
```

- [-] **Step 2: Run** `pytest tests/test_moves.py -q` — Expected: FAIL.
- [x] **Step 3: Implement `plan_moves`.** Moved pins = all pin points of the moved units. Carried = wires/junctions/labels/power symbols/no-connects/PWR_FLAGs whose whole connected piece (flood from a moved pin, stopping at any non-moved pin) touches only moved pins. Otherwise walk from the moved pin along its run to the first point with ≥ 3 connections or a non-moved pin: that walk is `removed`, its end is `island_point`.
- [x] **Step 4: Run** the same command — Expected: PASS.
- [x] **Step 5: Commit** `git commit -m "moves: plan carried and broken wiring"`

### Task 5: Apply moves — transform and landing check

**Files:**
- Modify: `src/kicad_mcp/moves.py`
- Test: `tests/test_moves.py`

**Interfaces:**
- Consumes: `Plan`, `Move` (Task 4); `PlacedSymbol.to_canvas`, `editor.placement_warnings`.
- Produces: `apply_moves(editor, index, plan: Plan, moves: list[Move]) -> dict` — transforms symbols (at, angle, mirror), their fields and the carried items with the same rigid transform about each move's symbol origin (group moves with `by` share one translation; `to` is the symbol origin, snapped to GRID); removes `plan.broken[*].removed`; raises `ToolInputError` (nothing changed in the tree) when a moved pin lands on another net's wire, pin or label, or a body overlaps another part.

- [x] **Step 1: Write tests**

```python
def test_translate_moves_symbol_fields_and_carried(...):
    assert _at(sch, "R1") == (x0 + 10.16, y0) and _field_at(sch, "R1", "Reference") == (fx0 + 10.16, fy0)
def test_rotate_keeps_fields_readable(...): assert _field_angle(sch, "R1", "Reference") in (0, 90)
def test_landing_on_other_net_is_refused(...):
    with pytest.raises(ToolInputError, match="lands on"): moves.apply_moves(...)
    assert sch.read_bytes() == before
```

- [-] **Step 2: Run** `pytest tests/test_moves.py -q` — Expected: FAIL.
- [x] **Step 3: Implement `apply_moves`.** Fields: offset from the symbol origin transformed with the symbol; field angle normalised to 0 or 90 so text never reads upside down.
- [x] **Step 4: Run** the same command — Expected: PASS.
- [x] **Step 5: Commit** `git commit -m "moves: transform parts and check where they land"`

### Task 6: Reconnect, verify, and the move_symbols tool

**Files:**
- Modify: `src/kicad_mcp/moves.py`, `src/kicad_mcp/server.py`
- Test: `tests/test_moves.py`

**Interfaces:**
- Consumes: `plan_moves`, `apply_moves`; `wiring._grid`, `router.route_islands`, `segments`, `wiring.verify_and_write` (Task 3); `SchematicBuilder.add_power_symbol(index, lib_id, target, direction)`, `add_label`, `add_global_label`, `add_junction`; `tidy.audit` totals; `tidy_view.sheet_image`.
- Produces: `move_and_verify(install, index, path, moves: list[dict], dry_run=False) -> dict` with `moved`, `carried`, `removed_wires`, `added_wires`, `fallbacks` (`[{net, pin, kind: "label"|"global_label"}]`), `power_symbols_added`, `audit_before`, `audit_after`, `verification`, `written`; MCP tool `move_symbols(path, moves, dry_run=False, picture=True, project_dir=None)`, EDIT, `@schematic_edit`, before/after PNGs of the box around the moved parts.

- [x] **Step 1: Write tests**

```python
def test_moved_part_rejoins_its_bus_with_a_junction(...):
    res = moves.move_and_verify(install, index, sch, [{"reference": "J2", "by": [0, 10.16]}])
    assert res["written"] and res["fallbacks"] == [] and _junction_count(sch) == j0 + 1
def test_cut_from_shared_gnd_gets_its_own_symbol(...): assert res["power_symbols_added"] == 1
def test_only_the_cut_island_is_joined(...):  # net drawn in two separate islands
    assert _wires_of(sch, "/N") >= other_island_wires  # other island untouched, no wire between islands
def test_drawing_outside_cut_runs_is_unchanged(...):
    # every wire/junction/label node not in plan.broken[*].removed serialises identically after the move
    assert _untouched_nodes(before_tree, after_tree, removed_uuids) == []
def test_global_net_fallback_is_a_global_label(..., monkeypatch):
    monkeypatch.setattr(moves, "route_islands", lambda *a, **k: None)
    assert res["fallbacks"][0]["kind"] == "global_label"
def test_swap_two_units_in_one_call(install, index, amplikt88):
    res = moves.move_and_verify(install, index, sch, [
        {"reference": "V2", "unit": 1, "to": v2b_at}, {"reference": "V2", "unit": 2, "to": v2a_at}], dry_run=True)
    assert res["verification"].startswith("passed")
```

- [-] **Step 2: Run** `pytest tests/test_moves.py tests/test_tool_annotations.py -q` — Expected: FAIL.
- [x] **Step 3: Implement.** For each `Cut`: power net → `add_power_symbol` with the lib_id of a power symbol already on that net, direction = pin outward. Signal net → `route_islands(grid, [goal cells of the drawing piece containing island_point], [moved pin cell], exits, avoid)`; junction where degree ≥ 3 (as `wiring._route_drawn`). No path → label of the net's kind (`global_label` if the net is in `geom.global_nets`, else local) on the moved pin. Then `verify_and_write`.
- [x] **Step 4: Run** the same command plus `tests/test_wiring.py tests/test_router.py` — Expected: PASS.
- [x] **Step 5: Commit** `git commit -m "move_symbols: reconnect, verify, tool"`

### Task 7: Docs and full run

**Files:**
- Modify: `README.md` (tool list: the three tools, one line each), `src/kicad_mcp/server.py` instructions string if it lists schematic tools.

- [x] **Step 1:** Add the README lines and, in the server's instructions, one sentence: tidy a drawn sheet with `schematic_audit`, then `redraw_nets` / `move_symbols`.
- [x] **Step 2: Run the full suite** `.venv/Scripts/python.exe -m pytest -q` — Expected: all pass except the two known `test_finishing` diff failures.
- [x] **Step 3: Commit** `git commit -m "Docs: schematic tidy tools"` (no push: the user decides when).
