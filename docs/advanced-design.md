# Iterative design with KiCad 10

Work on a saved project in a dedicated directory. Close editors before applying changes.
A board lock detected after a saved edit or checkpoint restore triggers
`kicad_reload`. Reload before saving in KiCad to avoid overwriting the change.
A server restart registers these tools. The mechanical tools need the optional
dependency installed with `python -m pip install -e ".[mechanical]"`.

## Optimization and repair

1. Run `project_checkpoint(project)` on the directory. It stores content-addressed
   copies of visible KiCad designs, rules, worksheets, local symbol and footprint
   libraries, tables and STEP/WRL assets in `.kicad-snapshots`. External libraries,
   hidden folders and backup folders are excluded. Keep the snapshot directory private.
   Use `listing=true` to see IDs or `restore=<id>` to restore one. Each file is
   replaced atomically. Interrupted restores can be repeated. Files created later remain.
2. Run `auto_fix_erc(schematic)` to read ERC. Supply only intentionally unused pins
   in `unused`, for example `{"U2":["3","7"]}`. A second ERC run must show a strict
   reduction before `apply=true` will publish. Review driver and power issues manually.
3. Preview `auto_design_optimize(board, iterations=4)`. The first trial refills zones.
   Later trials vary grid and via penalties and optionally try placement on alternate
   rounds. Use `place=false` for routed boards with constrained mechanics. The optimizer
   works on temporary copies with local project files. Use the same basename for the
   PCB, project and root schematic. Check `schematic_checked` in the metrics.
4. Inspect the history. Failed trials have a `failure`, refused ones a `reason`. A trial
   may never have more DRC errors, open connections, parity, ERC, DFM or placement
   conflicts. A new DRC error on different items or an increase in open
   connections on any net also blocks the change. With that kept, fewer of any
   of them is worth extra warnings. Otherwise the warnings may not grow either, and the
   copper has to get cheaper: track length in mm plus five per via, 10% of estimated
   wirelength and an optional via cost penalty. The BOM is fixed during routing.
   Rejected candidates leave the best copy intact. Inspect the resulting geometry
   and reports, since equal counts can still represent different issues.
5. Repeat with `apply=true` to save a winning PCB with a single-file recovery checkpoint.
   Optional `export=true` requests manufacturing output after clean checks. Use
   `auto_fix_drc` for DRC improvements alone, or `optimize_routing` for selected nets.
   These tools refill and reroute. They never add exclusions or relax rules.
   `auto_fix_drc` returns at once, with a `reason`, when the report is clean or holds
   only violations that rerouting cannot change, such as silkscreen.

## Schematic and circuit tools

`design_from_requirements` starts a new project from structured component data.
Give the directory, project name, dimensions in mm and a list like this one.

```json
[
  {"reference":"R1","value":"1k","lib_id":"Device:R","footprint":"Resistor_SMD:R_0603_1608Metric","assignments":{"1":"VIN","2":"MID"}},
  {"reference":"R2","value":"1k","lib_id":"Device:R","footprint":"Resistor_SMD:R_0603_1608Metric","assignments":{"1":"MID","2":"GND"}}
]
```

Creation runs in a temporary directory. Unknown pin assignments identify the
part and pin. Missing footprints also stop creation before any design files
are published. Correct the specifications and retry with the same name.

`auto_layout_schematic` lays a sheet out and saves it with `apply=True`. Check
`applied`, `reason` and `verification`: a changed netlist or an increased ERC
count prevents saving.

The default, `mode="rails"`, makes a sheet read as a circuit. It works stage by stage
(parts joined by signal nets, cut at connectors and large ICs): signal parts in
line, parts to a supply upright above them with the supply pin on top, parts to
ground upright below with ground at the foot, decoupling upright on its own.
A part whose pins do not allow it keeps its angle. Each stage is wired again,
names stay where stages meet, and frames are redrawn round the same parts (no
stage joins two frames). Neighbouring pins of a part on one supply share a symbol,
which stands clear of the names beside it. Parts read left to right: a mirror that
only turned the signal round is undone. A regulator keeps its output capacitors, and
connectors that only pass signals on to each other face each other, wired.
The result's `legibility` lists any text or part still on top of another and any part
drawn backwards, as `schematic_audit` does.
`columns` and `spacing_mm` do not apply. `change_symbols` draws parts with other library
symbols and lays the sheet out the same way. Sheets with buses or sub-sheets are refused.

A large sheet reads best split into titled blocks, one per function:

```json
"blocks": [
  {"title": "Connector", "parts": ["J4"]},
  {"title": "MCU", "parts": ["U1", "X1", "C[2-8]"]},
  {"title": "12 V outputs", "parts": ["Q1[356]", "U[578]", "R7?", "R8?", "D1[567]", "C2[456]"]}
]
```

`parts` takes references and globs; a later block wins a part two name, the
parts no block names go into "Other parts", and a pattern matching nothing or a
block without a title is refused. Each block is laid out by the rules above, so
a net inside it is wired and a net between blocks stays a name. Stages with the
same transistors and ICs stand in one column, lone two-pin parts in rows. The
frames tile the sheet left to right and top to bottom in the order given, each
wide enough for its title; the frames that held parts and their titles are
replaced, so it can be run again. A note inside a replaced frame stays by the
parts it was by, other notes go above or below the frames. PWR_FLAGs go in the
block using most of the supplies they mark.

Supplies and grounds are drawn as power symbols, never as labels. A bare voltage
takes the library's name (`5V` becomes net `+5V`), any other supply keeps its own
(`12V_IN`, on the +12V symbol). A supply no output feeds gets a PWR_FLAG, all of
them in one row. `power_symbols` lists the new names: run
`update_board_from_schematic` and the pads, tracks and zones take them. Where a
power symbol would join nets of other sheets the labels stay, and
`supplies_left_as_names` says so.

The other modes only move the parts, with their wiring, and then take texts off
what they cover; they also work on sheets with buses or sub-sheets.
`mode="grid"` orders symbols by shared nets and fits the grid to their extents,
the page margins and the title block; if it does not fit, adjust `columns` or
the paper size. `mode="functional"` draws supplies in rows. Connected groups ignore common
ground names. Each supply row orders connectors, protection, filters,
regulators and loads. Capacitors sit below their supply near the input
or output side when pin names identify it. Rows stay intact even if longer
than `columns`, which controls wrapping for remaining groups. Use larger
paper if a row cannot fit.

Roles are estimates based on references, library names, values and pins.
Shared rails can merge groups and signal diodes can look like protection.
The existing move router retains attached wiring, uses orthogonal routes,
prefers upright power symbols (ground below), and seeks clear label positions.
Inspect crossings and label fallbacks, especially on dense sheets. Existing
power symbols and free text are not independently rearranged.

- `explain_circuit` reads the whole hierarchy and explains the design from its wiring:
  each supply with its source, loads and decoupling; regulators with input, output,
  inductor and feedback divider; crystals, current shunts, LEDs, transistor switches
  and their drivers, dividers (ratio and voltage), RC filters (cut-off), pull-ups,
  protection, connectors, ICs with their supplies, and buses (I2C, SPI, UART, CAN,
  USB, SWD) with devices and pull-ups. `identify_circuit_blocks` returns the same
  blocks alone; `explain_circuit` with `brief` gives only the function and the short
  entries of `catalog_projects`. Parts no block explains are listed in `unexplained`. Roles are
  inferred from references, values, descriptions and pin names: check them.
  `generate_documentation` infers roles from part names. `check_missing_components` and
  `suggest_improvements` flag topology patterns such as missing I²C pull-ups.
- `catalog_projects` writes a Markdown resume of every project under a folder: what the
  circuit is for in the title, what it has as short entries (supplies, amplifiers, inputs, outputs, isolation, motor
  driver, processor, memory, clock, components, layers...), an isometric 3D picture and
  a link to the `.kicad_pro`. Connector signal names and board-side electrical pin types help classify inputs,
  outputs, bidirectional nets and nets of unknown direction. Run it again to add new projects and redo changed ones; large folders take
  several calls (`remaining`). "Panel" is yes when a panel board of the project lies in its
  folder (or `panel/`); "In production" comes from the `PRODUCTION` text variable of the
  project (Board Setup > Text Variables), and `PANEL` there overrides the panel. The link opens KiCad where the Markdown viewer hands
  local files to the system; web viewers such as GitHub download it instead.
- `catalog_circuits` scans the same directory independently and writes `CATALOG.md`
  and `circuit_catalog.json`. Both catalogs take `directory`, `output`, `limit` and
  `refresh`. Pass `refresh=True` only on the first batch of a full rebuild.
  Use `search_circuit_catalog` to find candidates by tag and voltage, inspect their
  pins, then call `reuse_circuit_block` for a draft or `add_catalog_block` for a new
  sheet. Confirm electrical suitability and MCU configuration before reuse.
- `validate_circuit` checks explicit pin connections and optional DC node ranges with
  ngspice. Verify the models and power sources before relying on operating points.
- `calculate_component_values` accepts positive SI inputs for dividers, pull-ups, RC
  timing and first-order filters. `power_budget` uses independent rails and
  `check_voltage_compatibility` compares supplied worst-case logic and absolute limits.
- `find_equivalent_parts` filters in-stock offers by package and by exact values or ranges
  of their fields and specs; parts that do not state a value are listed apart.
  Verify pinout, tolerances and operating conditions against both datasheets.

## Physical layout and verification

- `auto_place_components` can try quarter turns and balance SMD footprints on two
  faces. Through-hole parts reserve both sides during two-face placement.
  Ambiguous or empty references remain fixed. A longer estimated wire length
  is reported in `reason`. If the original placement was feasible, the longer
  proposal is discarded and its metrics appear in `rejected`.
  `compare_placement` checks courtyard polygons separately on each face.
  When a footprint lacks courtyards, it uses the footprint box on its mounting
  face. The default 0.5 mm gap adds space beyond the courtyard. Set
  `clearance_mm=0` to check overlaps alone. Project DRC exclusions and
  severity settings do not suppress this geometric check.
- `route_differential_pair` offsets a supplied centerline or connects two pad pairs
  on a single layer. With two pads per net it also joins the guide ends to the pads. It does not negotiate obstacles. `check_differential_pairs`
  approximates arcs with chords and uses equal layer spacing for via spans.
- `via_stitching` and `via_fencing` use the intersection of saved F.Cu and B.Cu pours.
  `optimize_ground_plane` adds missing pours, refills and optionally stitches.
  `generate_test_points` places pads at free front-track midpoints or specified sites.
  `place_bottom_test_points(board)` previews bottom-first placement for every
  named net except KiCad's unconnected-* names. Supply `nets` to restrict the set.
  It tries a bottom bed of nails first, then bottom flying probes for uncovered
  nets. Set `flying_probe=False` to skip this second pass. Each pass prefers
  existing round TP pads, then traces and filled zones. Remaining top options
  appear in `top_suggestions` and do not count as coverage. Set `allow_top=True`
  to include top flying-probe sites in the plan as a last resort. Writing them
  requires both `allow_top=True` and `apply=True`. The counts `bed_of_nails`,
  `bottom_flying` and `top_flying` distinguish the three access methods.
  With `allow_vias=True`, front traces can feed bottom contacts through a
  via and a short trace. Their dimensions follow the effective net class,
  raised to board minima including the annular ring. Stitching and fencing
  use the same via defaults. Review sensitive signals first.
  Coordinates use KiCad board axes in mm, without mirroring. Defaults are 1 mm
  pads, 2.54 mm pitch, 3 mm edge margin, 5 mm bottom component gap and 0.2 mm
  copper clearance. Flying probes use `probe_edge_mm=1`, `probe_gap_mm=1`
  and `probe_pitch_mm=1.27` with a pitch floor of pad diameter plus clearance.
  New sites on the same face stay at least one pad diameter plus 1 mm
  apart for the courtyard. Copper graphics and nearby off-centre track
  endpoints constrain via placement. Confirm the limits with the fixture supplier.
  `export_manufacturing` then writes the fixture files to `fabrication/fixture/`.
  It reads the saved test points again with the default limits, so pass the limits
  you placed with as `fixture={"pitch_mm": ...}` when they differ. Only test points
  count as contacts, not component pins.
  The greedy search reports uncovered nets and geometric coverage separately
  from DRC. It cannot certify probe travel, fixture supports or IPC compliance.
  Refill zones and configure the TestPoint library before use. `apply=True`
  writes only complete plans that pass the DRC comparison below.
  Preview first. A copper proposal is refused, with a `reason`, if DRC finds a new
  error, a newly open net or a new copper warning such as a dangling track. Errors
  the board already had do not block it. New silkscreen, courtyard or library
  warnings are listed in `new_warnings`.
- `check_emi_emc` flags geometric risks. `check_creepage_clearance` screens same-face
  planar separation using pad bounds and saved copper. It does not model slots,
  barriers, contamination, enclosure paths or insulation standards. Never use these
  results as electrical safety or EMC certification.
- `thermal_map` accepts finite loads of zero watts or more on known references.
  It solves a homogeneous steady-state mesh with convection on both faces.
  Inspect convergence. Calibrate conductivity and convection against the actual stack.
- `import_step_enclosure` reads bounds and applies a translation in KiCad STEP coordinates.
  `check_3d_collisions` intersects exported component solids and optionally a housing.
  Missing models and surface-only files limit coverage. Check the reference list.
- `verify_panel_package` compares a panel PCB to the panel branch of the fabrication
  ZIP or a panel Gerber folder, including available V-score comment layers.
