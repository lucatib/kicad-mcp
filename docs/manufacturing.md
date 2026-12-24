# Checks, parts and manufacturing

From a finished board to the files and parts a fab needs.

## Checks beyond DRC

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
  is refused, unless the server runs with `--trust-project-code` (see
  [What clients may reach](server.md#what-clients-may-reach)).
  It also takes a netlist file (`.cir`, `.ckt`, `.sp`, `.spice`), under the
  same rule for its `.control` block; `run_control=False` leaves the block out.
  `corners` runs the circuit once per set of values of its `.param` names or
  R, C and L parts, and `limits` judges measurements in every run:

  ```python
  simulate_spice("sim/buck.cir", ".tran 20n 300u uic", run_control=False,
                 corners={"l": ["0.75u", "1.1u"], "cout": ["80u", "160u"]},
                 limits={"vmax": {"measure": "max v(out) from=1u", "max": 5.25}})
  ```

  Each corner gets "pass", "fail" or "not measured", and each measurement its
  worst corner with the margin.
- KiKit drives the panel; set `KICAD_MCP_KIKIT` if it is not on `PATH`.
  Over stdio, or HTTP/SSE with `--trust-project-code` (see [What clients may reach](server.md#what-clients-may-reach)).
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
- `read_datasheet` returns a datasheet's text by page, or the lines around a
  search term, from an LCSC number, a link or a file; `render` returns pages
  as pictures, for curves, drawings and scans (it needs `pypdfium2`, in the
  `image` extra). It warns when the part's MPN is not in the text, when pages
  hold no text, and when the PDF does not name some characters (shown as `�`).
  It does not interpret the values. Files go up to 100 MB. A long manual is read
  for about 40 s a call: `next_page` says where to go on.

## Parts, stock and prices

LCSC/JLCPCB needs no key. `search_parts` matches resistors and capacitors by
value and package, and lists JLCPCB basic parts first. `m` is milli and `M`
is mega. Parts of another value or MOSFET channel are left out; `match` says
whether a part is `exact`, `unverified` (the catalogue does not state what was
asked) or `differs` (in tolerance, voltage or package). An unknown MPN finds
nothing. `assign_lcsc_parts`
fills the LCSC field of every BOM line from its value and footprint package.
`price_bom` costs the design for N boards at the quantity actually bought.
Each priced line includes its currency. `totals_by_currency` returns separate
subtotals without conversion. For mixed currencies, `currency`, `total` and
`per_board` are null.

LCSC's shop and JLCPCB's assembly service sell the same C numbers from separate
stocks at separate prices. `search_parts` shows JLCPCB's catalogue, from a copy
that can be weeks old; `get_part_offers` and `price_bom` show the LCSC shop as
it is now. `source` names which one a figure comes from. `get_part_offers` takes
one part number or a list, where each part that fails carries its own error.

`find_equivalent_parts` takes exact values and ranges with units, such as
`{"voltage": {"min": "40V"}, "rds_on": {"max": "5mΩ", "at": "10V"}, "stock":
{"min": 1000}}`. A part whose value is missing or unclear is listed under
`unknown`, never among the candidates.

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

## Manufacturing package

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
violations are kept in `<board>.kicad_mcp.json`. With `fab_house="jlcpcb"` or
`fab_house="pcbway"` it adds that fab's BOM and CPL columns, rotation corrections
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
that passes the [DRC checks](advanced-design.md). Pass the fixture maker's
limits as `fixture={"pitch_mm": 1.91, "edge_mm": 5}`; `fixture=False` skips it.

## Checking assembled boards

`check_board_assembly` compares photos of an assembled board with its design.
Photograph each face that has parts (`board_scan_guide` gives the setup), run
`prepare_board_photos` with `board_size_mm` set to the board's outline, then pass
the prepared folder and the `.kicad_pcb`:

| Verdict | Meaning |
|---|---|
| `ok` | the body covers its place |
| `missing` | the solder mask shows between the pads |
| `moved` | the body fits better elsewhere; `shift_mm` along the board's x and y |
| `turned` | the body's edges are turned by `turn_deg` |
| `unsure` | the body covers only part of its place |
| `fitted_but_dnp` | the design says not to fit it, and something is there |
| `not_visible` | no photo of that face |

Small shifts are allowed: 0.3 mm for SMD parts and 0.9 mm for through-hole
parts, which lean in a photo. Turns are checked from 12°, on SMD parts with a body of at least
4 mm² (SOIC, QFP and larger): smaller bodies show too few edges to tell.

The tool also returns sheets for every flagged or polarised part. Each sheet
shows the photo with the pads, body and pin 1 as designed, beside KiCad's 3D
picture of the design. Use them for what colour cannot show: a diode, LED or
chip the wrong way round, a wrong part, a solder bridge.

The check sees bodies, not joints. It cannot see solder under parts, cold
joints, or the colour of a black or white solder mask. It was tested on KiCad
3D renders of a board with known faults: all missing and moved parts and a 25°
turn were found, with no false alarm on the good board. A 90° turn of a 0603
resistor was not found: the body covers almost the same area. It has not yet
been tried on a photo of a real board.

### Judging a supplier's assembly

`review_board_assembly` turns the check into a report for one board: each
finding has a kind, a status, a confidence and its place in mm of that face's
prepared picture, and the board gets a score. It writes `<board>.json` and an
annotated picture per face (red defect, orange difference, yellow unknown,
green pass).

| Status | Meaning |
|---|---|
| `defect` | the photo shows the fault |
| `pass` | the photo shows it is right |
| `unknown` | the photo cannot settle it: never counted as a pass |
| `differs` | without a design: this board differs from the others |
| `refuted` | a reading the photo contradicts; it counts for nothing |

The program finds missing, moved, turned and wrongly fitted (DNP) parts, and
bridges between the pins of a part with several pins: a gap where only solder,
no mask, lies between two pads on different nets. What a phone photo shows
better to an eye than to a program is read by the assistant and checked here:

- a polarity mark (`{"kind": "polarity", "ref": "D1", "mark_mm": [x, y]}`) must
  stand out from the part's body and lie at the end, or corner, of the pad the
  design names (cathode, positive, negative or pin 1). A polarised part with no
  reading stays unknown;
- a bridge (`{"kind": "bridge", "pads": ["U1.3", "U1.4"]}`) is refuted where
  the mask parts the pads;
- a pad without solder, or with too much (`{"kind": "solder", "pads":
  ["U1.5"], "seen": "none"}`), must look unlike the part's other pads;
- a tombstone (`{"kind": "tombstone", "ref": "C3"}`) must leave the mask
  showing under the part.

Without the design, `compare_board_assemblies` lays photos of several boards of
the same model over the first one's and reports what differs, board by board.
With three boards or more, a board that differs where the others agree is the
odd one out, and that costs it score; with two, a difference belongs to
neither. Parts whose place is known (`parts`, or the board model of
`update_board_model`) are also compared one by one: missing or not, turned half
round, skewed, and against their own symmetry. Readings of a bridge, a
tombstone or a polarity mark are checked against the same place on the other
boards. Faults that are the same on every board are not seen this way.

`score_assembly_batch` scores suppliers from the saved reports: mean and worst
score, share of boards without defects, faults by kind, and `seen`, the share
of checks the photos settled. A score is 100 less, for each defect, its weight
times its confidence (missing, polarity and bridge 10; tombstone and DNP fitted
8; solder 5; moved 4; turned and skewed 3); an odd one out counts half.

Tried on the Raise RZ-FD10 example: from its photos, another photo of the same
board (other light, noise, sharpness and lie) and boards with painted faults.
Every fault was found where it was (a missing resistor, an SOIC turned half
round, a resistor skewed by 15°, a tombstone, a MiniMELF diode turned round, a
bridge between two SOIC pins) and the two photos of the good board raised
nothing. Real photos of different boards will also differ in glare and in how
tall parts lean: look at each difference before calling it a fault.
