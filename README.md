# kicad-mcp

<!-- mcp-name: io.github.lucatib/kicad-mcp -->

An MCP server for **KiCad 10** on Windows, Linux and macOS, covering the whole
path from an idea to the files a fab needs:
- new projects from KiCad's templates, schematic editing across hierarchical
  sheets, and annotation;
- live and file access to boards, with copper editing (tracks, vias, zones,
  keepouts, text) and autorouting;
- real parts with stock and prices from LCSC/JLCPCB, Octopart, Mouser and Digi-Key,
  and any LCSC part imported with its symbol, footprint and 3D model;
- checks: DRC with schematic parity, DFM against the fab's limits, impedance,
  current, net lengths, SPICE in ngspice, and symbol and footprint pinouts
  against the pin table in the part's datasheet;
- finishing: teardrops, length tuning with meanders;
- a full manufacturing package with Gerbers, drill files, BOM, placement files,
  assembly drawings, an interactive HTML BOM, a V-scored panel, schematic PDF
  and a zip;
- revision diff of boards and schematics, structural and visual, against a
  file or a git revision;
- Altium and OrCAD (Capture and Layout) import, and a Python escape hatch for everything else;
- stdio, or HTTP for clients on other machines.

Verified with KiCad 10.0.6, 10.0.7 and 10.0.8 (`kicad-python` 0.7.1/0.8.0, `mcp` 2.x).

Each tool's full behaviour is in its description, which the client reads. This
file covers installing it and what is worth knowing up front.

## Install

The package is `qbtapp-kicad-mcp` on PyPI and `io.github.lucatib/kicad-mcp` in the
MCP Registry, so clients with an MCP catalogue (VS Code's `@mcp` search, for
one) install it with `uvx qbtapp-kicad-mcp`. That Python has no `pcbnew`: schematic
tools, live boards (KiCad open with the PCB editor) and `kicad-cli` work, while
tools that read or write a board file on their own report that `pcbnew` is
missing. For everything, install it into KiCad's Python as below.

### Into KiCad's Python

`pcbnew` loads only in KiCad's own Python, so the venv is built from that
interpreter (with `--system-site-packages`). Then `pip` adds `kipy` and the MCP
SDK, and all three APIs run in one process.

| Platform | KiCad's Python |
|---|---|
| Windows, all users | `C:\Program Files\KiCad\10.0\bin\python.exe` |
| Windows, only me | `%LOCALAPPDATA%\Programs\KiCad\10.0\bin\python.exe` |
| Linux (distro package or PPA) | `/usr/bin/python3` (check `python3 -c "import pcbnew"`) |
| macOS | `/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3` |

```powershell
& "C:\Program Files\KiCad\10.0\bin\python.exe" -m venv --system-site-packages .venv
```

```powershell
.venv\Scripts\python.exe -m pip install -e .
```

```powershell
.venv\Scripts\python.exe -m kicad_mcp doctor
```

For `import_image` and `import_pdf_image` add the image extra (OpenCV,
RapidOCR, pdfium; Python 3.12 or older): `pip install -e ".[image]"`.

On Linux and macOS use `.venv/bin/python`. `doctor` checks every dependency,
the IPC server and the KiCad install it found, with a remedy for each failure.
For KiCad somewhere else (portable copy, other drive, several versions), set
`KICAD_MCP_KICAD_ROOT` to the folder that contains `bin`. Flatpak and AppImage
builds are not supported.

To update, run `git pull`. Run `pip install -e .` again when dependencies
change, then reconnect the server.

## Saved-design workflow

See the [advanced design guide](docs/advanced-design.md) for iterative optimization,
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
[Cortex-M in C](docs/firmware-peripherals.md#cortex-m-in-c).

With `blink_net`, the returned `content` is a standalone Arduino sketch
(arduino or esp32) or MicroPython main.py. Choose an exact net from
`schematic_pin_map` and verify the output and LED circuit before flashing.

For sourcing, pass priced rows from `price_bom` to `optimize_bom`.
An optional query and package on each row trigger a distributor search.
Review candidate specifications, then pass compatible offers with
`approved: true` in the row's offers array. Savings use available stock,
minimum orders and same-currency quotes, excluding freight and assembly fees.


## Client configuration

### Compact tool catalog

For a smaller initial context, append `--compact` to the server arguments
and reconnect the client. For example, use
`args = ["-m", "kicad_mcp", "--compact"]` with the project Python.
Omit the flag for the full named catalog.

Search with `search_tools(query="placement")` (ten results per page), then
pass an exact operation name as the query for its description, input schema
and channel. For example, call `kicad_read` with
`{"operation":"list_nets","arguments":{"board":"demo.kicad_pcb"}}`.
For a result marked `direct`, call the named tool with its arguments directly.

Compact mode groups client permissions by channel. A client approval for a
channel may cover every operation in that group. Use the full catalog if you
rely on per-tool restrictions. Local reads, writes and network operations
have separate channels. Python execution stays a separate tool and respects
`--no-script`. Server path restrictions still apply.


```json
{
  "mcpServers": {
    "kicad": {
      "command": "C:\\Workspace\\mcp_kicad\\.venv\\Scripts\\python.exe",
      "args": ["-m", "kicad_mcp"],
      "env": {}
    }
  }
}
```

### Over HTTP

```
.venv/bin/python -m kicad_mcp --http --port 8765
```

serves streamable HTTP at `http://127.0.0.1:8765/mcp` (`--sse` for the older
SSE transport). The tools read and write files and run KiCad scripts, so it
listens on loopback unless `--host` says otherwise, and any other address
needs `--token` (or `KICAD_MCP_TOKEN`): clients then send
`Authorization: Bearer <token>`. The same settings come from
`KICAD_MCP_TRANSPORT`, `KICAD_MCP_HOST`, `KICAD_MCP_PORT` and `KICAD_MCP_PATH`.
Put it behind TLS (a reverse proxy) before it leaves the LAN.

For a shared server use OAuth 2.1, as the MCP authorization specification
describes. The server is a resource server of your authorization server
(Keycloak, Entra ID, Auth0, Okta, Authentik…):

```
.venv/bin/python -m kicad_mcp --http --host 0.0.0.0 \
    --oauth-issuer https://login.example.com/realms/eda \
    --oauth-resource https://cad.example.com/mcp --oauth-scopes kicad
```

- It publishes its Protected Resource Metadata (RFC 9728) at
  `/.well-known/oauth-protected-resource/mcp`.
- It answers unauthenticated requests with 401 and a `WWW-Authenticate`
  header naming that metadata and the scope, so MCP clients find where to sign
  in on their own.
- It accepts only tokens that the issuer signed for this server: the audience
  must be `--oauth-resource` (RFC 8707), and the token must not be expired and
  must carry the scopes.
- JWT access tokens are checked against the issuer's keys, which are
  discovered through RFC 8414 or OpenID Connect and refetched when the keys
  rotate. Opaque tokens go through introspection (RFC 7662) with
  `--oauth-client-id` and `KICAD_MCP_OAUTH_CLIENT_SECRET`.
- `--oauth-audience` accepts another audience, such as a client id, for
  servers that do not support resource indicators.
- Every option also has a `KICAD_MCP_OAUTH_*` variable.

### What clients may reach

A token or OAuth decides who gets in; these decide what they can do once in.

- `--root DIR` (repeatable, or `KICAD_MCP_ROOTS` separated by `:`, `;` on
  Windows) limits every file and folder a tool takes to those folders and what
  is below them, symlinks resolved. A path outside is refused with
  `PathOutsideRootsError`. Live PCB calls also check the open board on each
  call and require a saved PCB under one of those roots. Let active calls
  finish before switching boards. KiCad 10.0.8 matches subsequent requests
  by filename, so a switch to a same-named PCB during a call can go
  undetected. Without `--root`, tools reach whatever the server account can.
- `--require-live-placement` makes `place_footprints` require the requested
  PCB to be open in KiCad. Placement then changes the editor in one undo step
  and the operator saves it in KiCad. If the editor cannot be reached or has
  a different PCB open, the tool returns an error. For a placement-only
  session, combine this flag and `--root` with a client allow-list of
  `get_board_summary`, `list_footprints`, `list_nets`, and `place_footprints`.
- `run_kicad_script` runs arbitrary Python, so it is offered only over stdio
  without `--root`. `--allow-script` (or `KICAD_MCP_ENABLE_SCRIPT=1`) offers it
  over HTTP/SSE or with roots too, and the script can then open any file;
  `--no-script` (or `KICAD_MCP_ENABLE_SCRIPT=0`) withdraws it over stdio.
- Project files can carry code: a KiKit preset Python (plugin sections,
  `post.script`), ngspice commands in a `.spiceinit`, in a `.control` block
  of an included model file or in the schematic's text. Over stdio they run as in KiCad. Over HTTP/SSE
  `export_manufacturing` makes no KiKit panel, and `simulate_spice` starts
  ngspice without `.spiceinit`, drops the schematic's `.control` block and
  refuses included ones. `--trust-project-code` (or `KICAD_MCP_TRUST_PROJECT_CODE=1`) runs them over
  HTTP/SSE as over stdio. Use it only when every project a client can open
  comes from people you trust: their files can then run commands on the server.
- `check_datasheet_pins` fetches a datasheet link only over http(s). Over
  HTTP/SSE it fetches only from public addresses, checking every redirect,
  so a client cannot make the server reach its own network. A local
  datasheet file must be under `--root`.

Over HTTP/SSE, the server prints the settings on startup. `kicad_status`
reports them under `access`. For a shared server:

```
.venv/bin/python -m kicad_mcp --http --host 0.0.0.0 --token "$TOKEN" --root /srv/eda/projects
```

Every tool carries MCP annotations (read-only, destructive, idempotent, open
world), so clients that honour them can run lookups without asking and ask
before a tool changes or removes what a design already has.

## Tools

| Area | Tools |
|---|---|
| Environment | `kicad_status` (install, live connection, Freerouting, ngspice, KiKit, parts providers, stale code), `install_freerouting` |
| Projects | `list_project_templates`, `create_project` (blank or from a KiCad template), `add_hierarchical_sheet`, `annotate_schematic` |
| Board, read (live, or a `.kicad_pcb` via `path`) | `get_board_summary`, `list_footprints`, `get_footprint`, `list_nets`, `get_layers`, `get_stackup`, `list_tracks_vias`, `list_zones`, `list_board_shapes`, `get_selection` (live only) |
| Board, checks | `validate_board_outline`, `run_drc` (schematic parity, zone refill), `accept_drc_violations`, `check_dfm`, `render_pcb_3d`, `board_statistics` |
| Board, edit | `update_board_from_schematic`, `place_footprints`, `add_board_footprint`, `set_board_outline`, `extend_board`, `set_net_classes` |
| Copper | `add_tracks`, `add_thermal_vias`, `add_zone`, `add_rule_area` (keepouts), `fill_zones`, `remove_zones`, `add_board_text`, `add_board_graphics` |
| Finishing | `add_teardrops`, `remove_teardrops` (KiCad's own teardrop zones), `tune_length` (meanders to a length or to match a net) |
| Routing | `route_board` (built-in grid router or Freerouting), `unroute_board` |
| Analysis | `calculate_impedance`, `trace_current` (IPC-2221), `net_lengths` (diff-pair skew, voltage drop), `simulate_spice` (ngspice) |
| Routing and firmware lookup | `view_pcb_net` (saved PCB crop by exact net and optional copper layer), `schematic_pin_map` (netlisted pins and peers by schematic reference) |
| Parts and cost | `search_parts`, `get_part_offers`, `import_lcsc_part` (symbol, footprint and 3D from an LCSC number), `assign_lcsc_parts`, `price_bom` |
| Manufacturing | `export_manufacturing` (complete package), `interactive_bom` (HTML, for hand assembly), `export_pcb` (any kicad-cli board format), `export_netlist`, `export_bom`, `export_schematic` |
| Revisions | `diff_revisions` (parts, nets, routing; overlay plots; against a file or a git revision) |
| Schematic, read | `open_schematic`, `list_schematic_symbols`, `schematic_netlist`, `find_parts`, `circuit_around`, `find_project_files`, `run_erc`, `list_variants`, `schematic_audit` (crossings, long and detouring wires, label-joined nets, with a marked picture) |
| Schematic, edit | `add_symbol_to_schematic`, `label_pins`, `set_symbol_fields`, `mark_pins_unused`, `rewire_power_symbol`, `move_symbol_fields`, `add_decoupling_capacitors`, `remove_symbols`, `disconnect_pins`, `rename_labels`, `edit_notes`, `route_nets`, `redraw_nets` (draw a drawn net again, shorter), `move_symbols` (move parts and keep every connection) |
| Generation | `create_pinout_schematic` (MCU sheet from a firmware pin map) |
| Libraries | `list_symbol_libraries`, `search_symbols`, `get_symbol_pins`, `create_library_symbol`, `search_footprints`, `get_library_footprint`, `create_library_footprint`, `check_datasheet_pins` (pins and pads against the datasheet's pin table) |
| Import | `import_altium` (`.SchDoc`/`.PcbDoc`/`.PrjPcb` to a linked KiCad project, variants included), `import_orcad` (Capture `.DSN` and Layout `.MAX` to a KiCad project, checked net by net), `import_pdf` (a schematic PDF from any CAD program to a KiCad project), `import_image` and `import_pdf_image` (a schematic picture or scanned PDF to a KiCad project) |
| Board photography | `board_scan_guide`, `start_board_scan`, `board_scan_status`, `capture_board_face`, `review_board_face`, `stop_board_scan` (a phone streams RTMP; the sharpest frame of each burst, reviewed, becomes the face's picture) |
| Reverse engineering | `update_board_model`, `check_board_model` (parts, pins and connections of a real board, measured facts apart from photo guesses) |
| Escape hatch | `run_kicad_script` (stdio only, unless `--allow-script`) |

Resources: `kicad://status`, `kicad://templates`, `kicad://fab-capabilities`,
`kicad://manufacturing-package`. Prompts: `design_review`,
`prepare_fabrication`, `new_board`, `cost_bom`.

### Manufacturing package

`export_manufacturing` writes everything a board needs to go to production,
in one call, beside the board:

```
fabrication/
  gerber/        every copper, mask, paste, silk and edge layer, drill files
                 (Excellon, PTH/NPTH separate), drill map PDF, drill report
  assembly/      <board>_bom.csv (grouped), <board>_positions.csv (pick and
                 place), <board>_placement.pdf (placement drawing, top and
                 bottom), <board>_top_bottom_2D_3D.pdf, <board>_ibom.html
                 (interactive BOM: click a line, see its parts on the board)
  fixture/       when the board has test points: <board>_test_points.csv,
                 <board>_test_coverage.csv, <board>_fixture_map.pdf,
                 <board>.d356 (IPC-D-356 netlist)
  panel/gerber/  the panel's Gerbers and drill, when kikit_panel.json is there
  mechanical/    STEP, IPC-2581, ODB++ on request
panel/<board>_panel.kicad_pcb   the KiKit panel, V-score lines on User.Comments
<board>.pdf                     the schematic (never inside fabrication/)
<board>_rev<N>_fabrication.zip  fabrication/ zipped, ready to upload
```

It refuses to run when KiCad holds unsaved changes. It also refuses when DRC
finds errors, unless they were accepted with `accept_drc_violations`; accepted
violations are kept in `<board>.kicad_mcp.json`. With `fab="jlcpcb"` or
`fab="pcbway"` it adds that fab's BOM and CPL columns, rotation corrections
included. File names, BOM columns and drawing titles are in English.

`fixture/` is for the test house. The point list gives net, position (same axes
as the pick and place file), side, pad diameter, and whether a bottom nail or a
flying probe reaches each point, with the largest standard nail (100, 75 or
50 mil) its nearest neighbour leaves room for. The coverage file lists the nets
each method reaches. A board without test points gets no `fixture/` folder; nets
left without a reachable point are named in `warnings`.
Preview `place_bottom_test_points` before export. New pads reserve courtyard
space even for flying probes. The tool takes via and track dimensions from
the net class and enforces board minima. It writes only a complete plan
that passes the [DRC checks](docs/advanced-design.md). Pass the fixture maker's
limits as `fixture={"pitch_mm": 1.91, "edge_mm": 5}`; `fixture=False` skips it.

### Parts, stock and prices

LCSC/JLCPCB needs no key. `search_parts` matches resistors and capacitors by
value and package, and lists JLCPCB basic parts first. `assign_lcsc_parts`
fills the LCSC field of every BOM line from its value and footprint package.
`price_bom` costs the design for N boards at the quantity actually bought.
Each priced line includes its currency. `totals_by_currency` returns separate
subtotals without conversion. For mixed currencies, `currency`, `total` and
`per_board` are null.

`import_lcsc_part` turns an LCSC number into a part ready to place: the
schematic symbol, the footprint and the STEP model, converted from the
JLCEDA/EasyEDA official library into the project's `LCSC.kicad_sym`,
`LCSC.pretty` and `LCSC.3dshapes`, registered in the project's library
tables. The symbol carries Datasheet, LCSC, MPN, Manufacturer and the JLCPCB
part class, so the BOM and the manufacturing package pick them up. With
`place` it also puts the part on a schematic, wired to its nets. Each part
names its source, JLCEDA/EasyEDA official library (https://lceda.cn/,
https://easyeda.com), as that library's terms ask.

For other distributors, set these in the server's `env`:

| Provider | Variables |
|---|---|
| Octopart (Nexar) | `KICAD_MCP_NEXAR_CLIENT_ID`, `KICAD_MCP_NEXAR_CLIENT_SECRET` |
| Mouser | `KICAD_MCP_MOUSER_API_KEY` |
| Digi-Key | `KICAD_MCP_DIGIKEY_CLIENT_ID`, `KICAD_MCP_DIGIKEY_CLIENT_SECRET` |

Queries carry only the part number or value searched.

### Checks beyond DRC

- `check_dfm` runs KiCad's DRC on a copy whose rules are the fab's minimums
  (JLCPCB or PCBWay, 2-layer or multilayer, `overrides` for advanced
  processes). It reports only what the fab cannot make.
- `calculate_impedance` reads the height, εr and copper thickness from the
  board's stackup. It gives Z0 and Zdiff, or the width for a target impedance.
- `simulate_spice` exports the SPICE netlist with kicad-cli and runs it in
  ngspice (`.op`, `.tran`, `.ac`, `.dc`). Install ngspice from the distro, or
  set `KICAD_MCP_NGSPICE`. The analysis is one line and probes are vector
  names, so neither can add a `.control` block. The tool writes its own block,
  which saves the results. A `.control` block in the schematic's text runs
  before it over stdio, and is shown under `schematic_control`: a `quit` in it
  stops ngspice before the results are saved. Over HTTP/SSE the schematic's
  block is not run, a `.spiceinit` is ignored and an included `.control` block
  is refused, unless the server runs with `--trust-project-code` (see "What
  clients may reach").
- KiKit drives the panel; set `KICAD_MCP_KIKIT` if it is not on `PATH`.
  Over stdio, or HTTP/SSE with `--trust-project-code` (see "What clients may reach").
- `check_datasheet_pins` reads the pin table in a part's datasheet PDF and
  compares it with the symbol's pins and the footprint's pads. It reports
  pins that are swapped, named differently, missing from the symbol or
  absent from the datasheet, and pads with no pin. The datasheet comes from
  the call, the symbol's Datasheet field or its LCSC part. Datasheets with a
  column or a table per package get the footprint's package, or the one
  passed as `package`. Names compare loosely: `DO/IO_{1}` = `DO (IO1)`,
  `~{CS}` = `/CS` = `CS#`, GND = VSS. Only pin tables are read: a pinout that
  is only drawn, or a scanned datasheet, gives `no_pin_table`. A long
  datasheet takes some seconds the first time (about 20 s for 200 pages);
  downloads and readings are cached.

### Schematic PDFs

`import_pdf` rebuilds a KiCad project when a schematic exists only as a PDF,
whichever program printed it: it reads the drawing, not a file format. It
needs a vector PDF (as CAD programs print them); scans go to `import_pdf_image`. The page's
grid is measured, so the drawing's own pitch need not be KiCad's: straight
strokes on that grid are wires and pins, anything else is symbol drawing, and
where the PDF is coloured the wires' colour settles it. Designators, values,
pin numbers and names come from the text beside each part; ground and supply
symbols, ports and labels name nets; junction dots and no-connect crosses are
kept. Each part becomes a project-library symbol drawn as the PDF drew it, at
its place, with the wiring moved onto KiCad's 1.27 mm grid. KiCad's netlist of
the result is compared with the netlist read from the page (which proves the
writing, not the reading), and `to_review` lists what was uncertain: guessed
pin numbers, parts without a designator, unnamed ground symbols. Hidden pins
and footprints are not in a PDF. Text extraction uses
[pdfminer.six](https://github.com/pdfminer/pdfminer.six) (MIT).

### Schematic images

`import_image` (PNG, JPEG, BMP, TIFF, WebP) and `import_pdf_image` (scanned
PDFs) rebuild a project from a picture of a schematic. The picture is
straightened, its text read by OCR (RapidOCR) and its lines traced into the
strokes a vector PDF would hold, then read and written as `import_pdf` does.
A page the tracer cannot follow (a photo, a hand drawing, a poor scan) comes
back as an image with `needs_reading`; the AI client reads it and calls again
with `circuit` (each part's designator, value and pins with their nets), and
those pages are drawn as boxes joined by net labels. The report's `reading`
says which way each page was read. OCR'd values and names deserve a check.

### Photographing a board from a phone

A phone streams video to the computer over RTMP; FFmpeg decodes 5 frames a
second and the server keeps, from each burst of 5, the sharpest (variance of
the Laplacian on the central half). Local (stdio) sessions only.

- On the computer: FFmpeg (`winget install Gyan.FFmpeg`, `brew install
  ffmpeg`, `sudo apt install ffmpeg`, or `KICAD_MCP_FFMPEG`) and
  `pip install -e ".[image]"`. Allow inbound TCP 1935 on the private network
  only; nothing changes firewall rules for you.
- On the phone: AnyCamera RTMP Streamer (iOS), tested on iPhone with a real
  board; it streams every camera mode the phone has. Any RTMP publisher works,
  such as Larix Broadcaster (iOS and Android). Stream to the `destination`
  `start_board_scan` returns (`rtmp://<address>:1935/live/iphone`).
- For the best pictures: rear main or telephoto camera, 4K H.264 at
  25-40 Mbit/s, keyframe 1 s, audio, overlays and stabilisation off. Phone on
  a stand, parallel to the board and square above it; diffuse light from two
  sides, no flash; focus and exposure locked; a ruler in the board plane for
  the scale. `board_scan_guide` gives the full checklist.

Then `capture_board_face` for `front`, check the preview, and
`review_board_face` to accept it with `scale_points` and `length_mm`, and
`landmarks` (holes or pins visible on both faces, same names on each); flip
the board and do `back`; `stop_board_scan` releases the port. Accepted faces
are `front-001.png`, `back-001.png` (a retake adds `-002`, never overwrites)
and `manifest.json` in a `board-scan-<time>` folder. A score only ranks a
burst: glare can score well on unreadable markings, so look before accepting.
RTMP is unencrypted: use a trusted private network.

### Modelling a board without documentation

`update_board_model` records what is known of a real board in a
`board_model.json`: parts, pins, connections and notes. A connection from a
multimeter (`source: continuity`) is a confirmed fact; one read from a photo is
a hypothesis with a confidence, and never confirms or replaces a measured one.
Ends are `REF.PIN`, or `J1.1.3` for row 1, column 3 of a connector. A change
that would leave errors is not written.

`check_board_model` lists errors, warnings, the nets (each confirmed or still a
hypothesis) and `to_measure`, the guesses to check with the multimeter, least
certain first. Reading a continuity table and drawing the schematic from the
model are not there yet.

### Importing into an existing project

`import_pdf`, `import_image` and `import_pdf_image` take `mode`: `new` makes a
new project, `add` adds each page as a new sheet under the root of an existing
project (`project`, or the one open in KiCad), and `auto` (default) adds a
single page to the project open in KiCad and makes a new project otherwise.
The open project is the PCB editor's, or one a running KiCad window names.
Added sheets keep their symbols in the project library `<project>_imported`;
designators the project already uses move to 9xx, supply symbols join the
project's supplies and net labels become global labels. Save in KiCad before
importing, then reload the schematic there (File > Revert).

### OrCAD Capture and Layout

`import_orcad` reads a Capture `.DSN` (the OLE file Capture saves) without
Capture: every page becomes a sheet under a root sheet, packages become KiCad
symbols with their units, Capture's invisible power pins become hidden power
pins, globals become power symbols, ports and off-page connectors global
labels. OrCAD Layout footprint names (`SM/R_0603`, `SOG.050/8/...`,
`CPCYL1/D.650/LS.300/...`) map to KiCad's libraries where a rule knows them;
the rest are listed, with the OrCAD name kept in an `OrCAD_Footprint` field.
The result is checked against Capture's own connectivity, pin by pin, and
`aligned` says whether every net matches. The record layout follows
[OpenOrCadParser](https://github.com/Werni2A/OpenOrCadParser) (MIT, Dominik Wernberger).

The OrCAD Layout board (`.MAX`, the one beside the `.DSN`, or `board=`) comes
too, read directly (the format was worked out for this project and checked
against Layout's own Gerbers and drill file: every pad, via and hole lands
where Layout put it, at its size). Each part keeps its own pads, padstacks
(mask and paste openings included), silkscreen, assembly drawing and place
outline (as courtyard); tracks, vias, free vias, copper areas and pours, the
outline and the free drawing follow, and the project takes Layout's spacing
rule. The footprints go into `<name>.pretty` and the schematic points at
them. Pads take their nets from the schematic; where Layout's copper joins
pads the schematic keeps apart, the report says so, with KiCad's parity and
DRC beside it.

### Asking about a design

`find_parts` and `circuit_around` read kicad-cli's netlist of the root
schematic, so they see every sheet.

- `find_parts` searches description, value, keywords, fields and sheet. It also
  takes a value range: `{"reference": "R*", "max_value": 0.1, "min_value": 0.0001}`
  returns the shunts and skips the 0R links.
- `circuit_around` shows what is wired to a part or a net, `hops` out. It stops
  at supply, ground and wide nets and lists them as the boundary.

`list_schematic_symbols` walks the whole hierarchy, and `schematic_netlist`
filters by reference or net and returns results in pages.

### Autorouting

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
- **Alerts on screen.** A failed board edit, or a board file written while
  KiCad has it open, is announced on the PC (message box on Windows, alert on
  macOS). On Linux, install Zenity or KDialog for a persistent dialog.
  While it stays open, further edits to the same schematic sheets do not
  open another dialog. The fallback `notify-send` requests no expiry, but
  the desktop controls dismissal and only the 20-second grouping applies
  to schematic edits. Dry runs are silent. Set
  `KICAD_MCP_NOTIFY=0` to switch alerts off.
- **Open the PCB editor from the project manager.** KiCad's API serves only open
  editors, and a standalone `pcbnew` is a different process.
- **Schematics are file-based.** KiCad 10 has no schematic API. If a schematic
  is open while a tool edits it, use File > Revert in KiCad, and don't save
  first. Save your own edits before asking for a file-based change.
  After a successful edit the server checks for `~name.kicad_sch.lck`. A
  series of edits gives one reload alert naming every changed sheet, 20
  seconds after the last edit, and none while an alert for the same sheets is
  still on screen; each call's result carries `kicad_reload` at once. Set
  `KICAD_MCP_NOTIFY=0` to suppress popups while keeping the `kicad_reload` result. Restart the MCP server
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
  is off unless `--allow-script` (see "What clients may reach").

## Tests

```powershell
.venv\Scripts\python.exe -m pytest -q
```

The suite runs on up to 8 processes (`-n0` for a single one), with KiCad
settings of its own rather than yours. `requires_kicad`
tests need an install. `slow` tests are skipped by default: `-m slow` runs only
them, `-m ""` runs everything. Live IPC behaviour is checked by hand.

## License

MIT

### Import workflow

Public installations complete imports with the available converters and report limitations.
For internal development set `KICAD_MCP_IMPORT_MODE=internal` in the server environment.
When `import_policy.blocked` is true, treat output as diagnostic only. Stop downstream work,
fix and test the MCP, restart it and repeat the import. Review source disagreements separately.
