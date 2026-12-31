# Importing designs

Schematic PDFs and pictures, OrCAD, Eagle, EasyEDA, Multisim, and adding to an existing project. For Altium 3D models see [Altium 3D import](altium-3d.md).

## Schematic PDFs

`import_pdf` rebuilds a KiCad project when a schematic exists only as a PDF,
whichever program printed it: it reads the drawing, not a file format. It
needs a vector PDF (as CAD programs print them); scans go to `import_pdf_image`. The page's
grid is measured, so the drawing's own pitch need not be KiCad's: straight
strokes on that grid are wires and pins, anything else is symbol drawing, and
where the PDF is coloured the wires' colour settles it. Designators, values,
pin numbers and names come from the text beside each part; ground and supply
symbols, ports and labels name nets; junction dots and no-connect crosses are
kept. A thick line with a bus's name (`DATA[0:31]`) or with slanted entries
becomes a KiCad bus, `DATA[0..31]`, with its entries. Each part becomes a project-library symbol drawn as the PDF drew it, at
its place, with the wiring moved onto KiCad's 1.27 mm grid. KiCad's netlist of
the result is compared with the netlist read from the page (which proves the
writing, not the reading), and `to_review` lists what was uncertain: guessed
pin numbers, parts without a designator, unnamed ground symbols. Hidden pins
and footprints are not in a PDF.

Some programs plot their lettering as short lines, so the PDF has no text. Then the
strokes that make letters are told from the drawing and read by OCR (the `image`
extra), all alike letters voting on what they are; wires and pins keep their exact
lines. Such drawings often mark each pin's tip with a dot or a small cross and keep
to no grid: the marks then tell parts from wires. The report lists the pages under
`text_read_by_ocr_on_pages`; check their names and values. Words given as many small
pictures are read the same way, and lines given as thin filled shapes become lines again.
A page that is one scanned picture has no lines: use `import_pdf_image` for it.

Text extraction uses
[pdfminer.six](https://github.com/pdfminer/pdfminer.six) (MIT).

## Schematic images

`import_image` (PNG, JPEG, BMP, TIFF, WebP) and `import_pdf_image` (scanned
PDFs) rebuild a project from
a picture of a schematic. The picture is
straightened, its text read by OCR (RapidOCR) and its lines traced into the
strokes a vector PDF would hold, then read and written as `import_pdf` does.
A page the tracer cannot follow (a photo, a hand drawing, a poor scan) comes
back as an image with `needs_reading`; the AI client reads it and calls again
with `circuit` (each part's designator, value and pins with their nets), and
those pages are drawn as boxes joined by net labels. The report's `reading`
says which way each page was read. OCR'd values and names deserve a check.

## Importing into an existing project

`import_pdf`, `import_image`, `import_pdf_image`, `import_eagle`, `import_easyeda` and `import_multisim` take `mode`: `new` makes a
new project, `add` adds each page as a new sheet under the root of an existing
project (`project`, or the one open in KiCad), and `auto` (default) adds a
single page to the project open in KiCad and makes a new project otherwise.
The open project is the PCB editor's, or one a running KiCad window names.
Added sheets keep their symbols in the project library `<project>_imported`;
designators the project already uses move to 9xx, supply symbols join the
project's supplies and net labels become global labels. Save in KiCad before
importing, then reload the schematic there (File > Revert).

## OrCAD Capture and Layout

`import_orcad` reads a Capture `.DSN` (the OLE file Capture saves) without
Capture: every page becomes a sheet under a root sheet, packages become KiCad
symbols with their units, Capture's invisible power pins become hidden power
pins, globals become power symbols, ports and off-page connectors global
labels. Hierarchical blocks become sheets with their pins. A design with several
schematics is imported one at a time: the one the board was made from, or the one
named by `schematic`. OrCAD Layout footprint names (`SM/R_0603`, `SOG.050/8/...`,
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

## Eagle

`import_eagle` reads the `.sch` of Eagle, both the binary one of versions 3 to 5
and the XML one from version 6. Sheets, parts with their gates as units, supply
symbols, wires, junctions and labels are converted, and KiCad's netlist is compared
with the pins and pads Eagle stores for each net.

A `.brd` of the same name beside the schematic comes along (`board=` names another,
`board=False` leaves it out), and the result is one project:

- KiCad's own reader converts the board. Its footprints are linked to the symbols by
  designator and saved in `<name>.pretty`.
- The pads each net joins are compared twice, with the `.brd` (Eagle 6 and later) and with the schematic;
  then the board takes the schematic's net names, and KiCad's parity check runs.
- `aligned` is true only when all of it agrees. `board` in the report lists parts that are
  only on one side, pads and pins that differ, and values that were not the same.

A board found beside the schematic that KiCad cannot read is reported, and the schematic is converted
without it. Not converted: Eagle's modules (hierarchical blocks) and its design rules. The XML reader and
the link to the board are tested on a small project written for the purpose, not yet on real ones.

## EasyEDA

`import_easyeda` reads the schematic `.json` of EasyEDA Standard (File > Export > EasyEDA), a single sheet
or a project of several, and joins its board to it as `import_eagle` does. The board is the `.json` in the same folder that
holds the same parts; `board=` names it, `board=False` leaves it out. If two boards fit equally well, none is
taken: name it.

EasyEDA stores no netlist in a schematic, so the nets are read from the drawing by its rules: wires join
where one ends on another or at a junction, and equal names are one net on every sheet. `schematic_aligned`
therefore says that the writing is faithful to that reading. The board holds the nets EasyEDA itself wrote, so
the comparison with it is the independent check: without a board, look the nets over.

Parts keep their package and LCSC number in fields, and sub-parts (`U1.1`, `U1.2`) become units. Not converted:
design rules, and schematics of EasyEDA Pro (for these use `import_board` for the board and `import_pdf` on
a printed schematic). Tested on a small project written for the purpose, not yet on real ones.

## Eagle, EasyEDA, PADS and Allegro boards

`import_board` converts a board with KiCad's own readers, run in a process of their own, into a
project folder with the board, its DRC report and `import_report.json`. It is for boards without a schematic (an Eagle or EasyEDA Standard board that has one goes to `import_eagle` or `import_easyeda`). Design rules and net classes are KiCad's defaults:
set them before trusting the DRC.

| Source | File | Nets compared with the source | Tested |
|---|---|---|---|
| Eagle 6 and later | `.brd` (XML) | yes | small test board |
| Eagle 5 and earlier | `.brd` (binary) | no | no: depends on KiCad's reader |
| EasyEDA Standard | `.json` | yes | small test board |
| EasyEDA Pro | `.epro`, `.zip` | no | no |
| PADS | ASCII `.asc` | yes | small test board |
| Allegro | `.brd`, Fabmaster export | no | no |

KiCad's readers can leave something out without saying so: a PADS part whose decal they
do not understand arrives without pads. That is why `aligned` compares the pads each net joins
with those written in the source, and `issues` lists parts without pads. `aligned: null` means nothing
was compared: check the board by eye. A real board in one of these formats, attached to an issue or
added as a test in a pull request, is the best help.

## Multisim

`import_multisim` reads the `.ms11` to `.ms14` schematics of NI Multisim and
compares KiCad's netlist with the nodes stored for the simulator. Models,
analyses and instrument settings are left out. Multisim 10 and earlier use an
undocumented form: save the design again in a later version, or print it to PDF.

## Formats not read

KiCad's own importers do not open these files, and these tools do not either:
Allegro boards of the 13.x format, PADS binary schematics and boards (KiCad
reads PADS ASCII exports), Multisim 10 and earlier. A PDF print of the
schematic goes through `import_pdf`.

## Import workflow

Public installations complete imports with the available converters and report limitations.
For internal development set `KICAD_MCP_IMPORT_MODE=internal` in the server environment.
When `import_policy.blocked` is true, treat output as diagnostic only. Stop downstream work,
fix and test the MCP, restart it and repeat the import. Review source disagreements separately.
