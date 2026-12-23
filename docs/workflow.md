# Working on a design

Checkpoints, placement, checks, questions about a design, routing, and how live and file edits behave.

## Saved-design workflow

See the [advanced design guide](advanced-design.md) for iterative optimization,
DRC and ERC repair, two-sided placement, circuit checks, STEP and panel verification.

Reinstall the project dependencies (including Shapely 2) and restart the
server. Use `search_tools` with a keyword or category to browse the active
catalogue. These tools read saved files. Save any live edits first.

1. Call `create_checkpoint(path)` before editing a file. Each distinct
   file version is stored once in a hidden sibling directory named
   `.<filename>.checkpoints`. Keep that directory private. Repeat for
   each sheet, PCB, project and rules file you want to protect.
   `list_checkpoints` returns the IDs, `compare_checkpoints(path, first, second)`
   returns a bounded text diff (omit second for the current file).
   Close the editor before `restore_checkpoint(path, checkpoint)`. It saves
   the current bytes if present and replaces that single file atomically.
2. On an unrouted PCB, `auto_place_components(board, fixed=["J1"])`
   previews grid translations. It places connectors near edges, scores
   shared nets and favours C-to-U proximity. By default it keeps existing rotations
   and sides, treats both faces as occupied, respects locks, board holes
   and placement keepouts, and ignores existing traces. Inspect `complete`,
   unplaced references, box clashes and half-perimeter wirelength.
   Use `compare_placement` for alternative lists of reference/x/y moves.
   Only apply reviewed moves with `place_footprints`, then run DRC.
3. Refill zones and save. `analyze_return_paths` projects segmented signal
   tracks onto a specified ground fill. `check_decoupling` measures U-to-C
   pad distances for explicit supply nets. `check_differential_pairs`
   reports skew and parallel edge spacing with segmented arcs and
   estimated via spans. `analyze_thermal` uses user-supplied watts, junction-to-
   ambient thermal resistance in K/W and temperature limits per reference.
   These are screening checks. Verify actual routing and thermal conditions.
4. `design_review` combines DRC, outline, placement and DFM reports.
   Supply the matching schematic for ERC and parity, supplies for capacitor
   checks and a CAM archive path for readback. Inspect each report even if
   `execution_errors` is empty.
5. After `export_manufacturing`, use `verify_manufacturing_package(board, path)`
   with its ZIP or gerber directory and the same variant. It reads copper
   order, linear profile dimensions and drill counts, and compares CAM files
   to a fresh export excluding timestamps. Use the same KiCad version.
   Curved profiles retain the file comparison and job size. Panel and
   assembly files are excluded. This cannot detect a systematic exporter bug.

For firmware, `generate_firmware_pinout(path, "U1", "esp32")` returns text
and skipped pins. Targets are arduino, esp32, micropython, stm32, zephyr and cortex_m.
Use overrides such as `{"12":"GPIO5"}` for ambiguous functions. Zephyr
macros require the GPIO bindings header and assume active high. Verify
function selection and board numbering before compiling.

To turn source text into a KiCad MCU sheet and back, call these MCP tools in order.

```python
pins = extract_firmware_pinout("#define PIN_LED 4")
sheet = create_pinout_schematic("demo.kicad_sch", "RF_Module:ESP32-S3-MINI-1",
                                pins["assignments"])
program = generate_firmware_pinout("demo.kicad_sch", "U1", "esp32", blink_net="/LED")
```

Review `skipped_lines` before creating the sheet and check `unmatched_assignments` afterward.
The extractor handles simple literal PIN_NAME or NAME_PIN definitions, including
the five generated formats. Use active declarations only. It does no preprocessing
or expression evaluation. Numbers mean GPIO IDs. Net aliases are normalized to
uppercase identifiers. Add external circuitry separately.

`generate_peripheral_firmware(path, "U1", "cortex_m")` writes C diagnostics with
startup code, drivers and linker script for STM32 F0, F1, F3, F4, F7, G0, G4
and L4, nRF52, LPC17xx, KL25Z, SAMD21, RP2040, RP2350 and EFM32G.
`create_firmware_schematic` turns that C, or the pin setup of a vendor's SDK,
back into a sheet. See
[Cortex-M in C](firmware-peripherals.md#cortex-m-in-c).

With `blink_net`, the returned `content` is a standalone Arduino sketch
(arduino or esp32) or MicroPython main.py. Choose an exact net from
`schematic_pin_map` and verify the output and LED circuit before flashing.

For sourcing, pass priced rows from `price_bom` to `optimize_bom`.
An optional query and package on each row trigger a distributor search.
Review candidate specifications, then pass compatible offers with
`approved: true` in the row's offers array. Savings use available stock,
minimum orders and same-currency quotes, excluding freight and assembly fees.

## Asking about a design

`find_parts` and `circuit_around` read kicad-cli's netlist of the root
schematic, so they see every sheet.

- `find_parts` searches description, value, keywords, fields and sheet. It also
  takes a value range: `{"reference": "R*", "max_value": 0.1, "min_value": 0.0001}`
  returns the shunts and skips the 0R links.
- `circuit_around` shows what is wired to a part or a net, `hops` out. It stops
  at supply, ground and wide nets and lists them as the boundary.

`list_schematic_symbols` walks the whole hierarchy, and `schematic_netlist`
filters by reference or net and returns results in pages.

## Autorouting

`route_board` defaults to the built-in grid router. It follows net classes, the
`.kicad_dru` custom rules, zones and keepouts, and routes in parallel on large
jobs. It follows the board outline around cutouts and recesses. Kept arcs,
copper text, graphics and custom pads constrain the route. The router does
not shove tracks aside.

`router="freerouting"` exports the board to Specctra DSN, runs
[Freerouting](https://github.com/freerouting/freerouting) and imports the result.
It completes dense boards, but it follows only the net classes, not the
`.kicad_dru` rules, and it refuses a board with locked tracks or vias. After
either router, run `run_drc`.

A route that leaves connections open is reported but not applied. With
`allow_partial=True` what was routed is laid anyway. Tracks taken up for a net
that then failed are lost, unless you also pass `keep_existing=True`. Locked
copper always stays.

`install_freerouting` installs the latest Freerouting CLI release, which brings
its own Java. It checks the download against the published SHA-256 and unpacks
it under `%LOCALAPPDATA%\kicad-mcp\freerouting`. `kicad_status` reports whether
it is `up_to_date`. To use another copy, set `KICAD_MCP_FREEROUTING` to a
`freerouting-cli` or a `.jar`. Freerouting runs with no console window.

## Worth knowing

- **Live board vs file.** Board read tools ask the board open in the PCB editor,
  unsaved edits included. With `path` they read the saved file through `pcbnew`,
  and KiCad can stay closed.
- **Edits to the open board.** `place_footprints`, `extend_board`, `route_board`
  and `unroute_board` edit the open board as one undo step, which you save. The
  other editing tools write files, also when KiCad has the board open
  (`~name.kicad_pcb.lck`): use File > Revert, and don't save first. Reverting
  drops edits you had not saved. `set_net_classes` is the exception and refuses
  an open board, because KiCad would save its project settings over the change.
- **Changing sides in the open board.** Give each footprint that changes sides
  one placement containing its desired side and any new position and angle.
  Splitting a flip across rows for the same reference is rejected before editing.
  KiCad mirrors the footprint in a temporary commit for combined edits. The
  server drops that commit and applies the combined result in the batch's
  single undo step. Only when a batch combines a flip with a move or rotation
  does the server recheck all target footprints before writing. If a target
  changed, check its actual layer in KiCad and refresh the placement before retrying.
  Check copper layers and connectivity after dragging tracks.
- **Alerts on screen.** What you have to know or do (a failed board edit, a file
  written while KiCad has it open, photos needed, a stopped phone stream) goes to
  the assistant, which tells you; what happens between two calls comes with the
  next result. Ask it to enable dialogs (`enable_dialogs`) to have it also on the
  PC's screen (message box on Windows, alert on macOS); the choice is kept. On Linux, install Zenity or KDialog for a persistent dialog.
  While it stays open, further edits to the same schematic sheets do not
  open another dialog. The fallback `notify-send` requests no expiry, but
  the desktop controls dismissal and only the 20-second grouping applies
  to schematic edits. Dry runs are silent. `KICAD_MCP_NOTIFY`
  (`1` or `0`) wins over the saved choice.
- **Open the PCB editor from the project manager.** KiCad's API serves only open
  editors, and a standalone `pcbnew` is a different process.
- **Schematics are file-based.** KiCad 10 has no schematic API. If a schematic
  is open while a tool edits it, use File > Revert in KiCad, and don't save
  first. Save your own edits before asking for a file-based change.
  After a successful edit the server checks for `~name.kicad_sch.lck`. A
  series of edits gives one reload alert naming every changed sheet, 20
  seconds after the last edit, and none while an alert for the same sheets is
  still on screen; each call's result carries `kicad_reload` at once. The alerts need dialogs enabled; `kicad_reload` does not. Restart the MCP server
  after updating its code.
- **Hierarchy.** Symbols are annotated per sheet use, and references are unique
  across the project. A local label stays on its sheet; rails become power
  symbols, and global nets become global labels.
- **Libraries** resolve as in KiCad: global and project tables, nested tables
  and `${...}` path variables.
- **Stale server.** After a `git pull`, a running server still has the old code.
  `kicad_status` reports `server.code: stale`. Reconnect the server or restart
  the client.
- **`run_kicad_script` runs arbitrary Python with your privileges.** It is there
  for full API access over stdio. Use it only with files you trust. Over HTTP it
  is off unless `--allow-script` (see [What clients may reach](server.md#what-clients-may-reach)).
