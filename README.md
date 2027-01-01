# kicad-mcp

<!-- mcp-name: io.github.lucatib/kicad-mcp -->

An MCP server that lets an AI assistant work in **KiCad 10**, from an idea to the
files a fab needs: schematics, boards, routing, checks, real parts with prices,
manufacturing files and panels, assembly checks, and import from Altium, OrCAD,
PDFs and pictures.
Windows, Linux and macOS; tested with KiCad 10.0.6 to 10.0.9.

Ask your assistant for a result: it picks the tools. See the [examples](#examples).

```mermaid
%%{init: {"theme": "base", "flowchart": {"curve": "basis", "nodeSpacing": 30, "rankSpacing": 45, "padding": 14}, "themeVariables": {"primaryColor": "#1e293b", "primaryTextColor": "#f8fafc", "primaryBorderColor": "#475569", "lineColor": "#94a3b8", "textColor": "#94a3b8", "edgeLabelBackground": "#0f172a", "clusterBkg": "#0f172a", "clusterBorder": "#334155", "fontSize": "15px"}}}%%
flowchart LR
    subgraph bg [" "]
        direction LR
        subgraph col [" "]
            direction TB
            sch("Schematic<br>draw, edit and check")
            subgraph opt [" Optional import "]
                imp(["Altium · OrCAD<br>PDF · picture"])
            end
            imp -.-> sch
            subgraph low [" "]
                parts("Find parts<br>and prices")
            end
            parts <==> sch
        end
        sch <===> pcb("Layout and routing<br>grid or Freerouting")
        pcb ==> fab("Production<br>files")
        fab ==> panel("Panelization")
        panel ==> asm{{"Assembly quality<br>from photos"}}
        asm -.->|fix| pcb
    end
    classDef src fill:#334155,stroke:#64748b,color:#e2e8f0,stroke-dasharray:4 3
    classDef design fill:#1e3a8a,stroke:#3b82f6,color:#eff6ff,stroke-width:2px
    classDef layout fill:#134e4a,stroke:#14b8a6,color:#f0fdfa,stroke-width:2px
    classDef make fill:#3b0764,stroke:#a855f7,color:#faf5ff,stroke-width:2px
    classDef check fill:#78350f,stroke:#f59e0b,color:#fffbeb,stroke-width:2px
    style bg fill:#0f172a,stroke:#0f172a
    style col fill:none,stroke:none
    style low fill:none,stroke:none
    style opt fill:none,stroke:#64748b,stroke-dasharray:5 4
    class imp src
    class sch,parts design
    class pcb layout
    class fab,panel make
    class asm check
    click imp "https://github.com/lucatib/kicad-mcp#import"
    click sch "https://github.com/lucatib/kicad-mcp#schematics"
    click parts "https://github.com/lucatib/kicad-mcp#parts-and-cost"
    click pcb "https://github.com/lucatib/kicad-mcp#routing-and-copper"
    click fab "https://github.com/lucatib/kicad-mcp#manufacturing-and-export"
    click panel "https://github.com/lucatib/kicad-mcp#manufacturing-and-export"
    click asm "https://github.com/lucatib/kicad-mcp#manufacturing-and-export"
```

Tools for each step: [Schematic](#schematics) ([import](#import),
[checks](#circuit-checks-and-simulation)) · [Parts and prices](#parts-and-cost) ·
[Layout](#boards) and [routing](#routing-and-copper) ([checks](#board-checks-and-analysis)) ·
[Production files, panelization and assembly quality](#manufacturing-and-export)

## Tools

**181 tools in 12 categories.** Plus a phone app,
[PWA Camera](https://github.com/lucatib/pwa-camera), to photograph real boards with them.
Each category links to its tools below. `search_tools` searches them from the client.

| Category | Tools | Groups |
|---|---:|---|
| [Projects and environment](#projects-and-environment) | 16 | Environment (6), Projects (4), Checkpoints and revisions (6) |
| [Schematics](#schematics) | 34 | Read and ask (9), Edit (15), Tidy the drawing (6), Circuit catalog (4) |
| [Circuit checks and simulation](#circuit-checks-and-simulation) | 8 | Rules and connections (5), Calculate and simulate (3) |
| [Symbol and footprint libraries](#symbol-and-footprint-libraries) | 9 | Symbols (4), Footprints (3), Datasheets (2) |
| [Boards](#boards) | 25 | Read (13), Outline, rules and graphics (6), Placement (4), Test points (2) |
| [Routing and copper](#routing-and-copper) | 16 | Routing (6), Zones and ground (5), Vias and teardrops (5) |
| [Board checks and analysis](#board-checks-and-analysis) | 20 | Rules and review (9), Signals and power (7), Thermal and mechanical (4) |
| [Parts and cost](#parts-and-cost) | 7 | Find parts (4), BOM cost (3) |
| [Manufacturing and export](#manufacturing-and-export) | 14 | Production package (3), Single exports (7), Assembled boards (4) |
| [Import](#import) | 9 | CAD files (6), PDFs and pictures (3) |
| [Firmware](#firmware) | 5 | Pinouts (4), Test programs (1) |
| [Undocumented boards](#undocumented-boards) | 18 | Phone photographs (7), Board model (11) |

Also four prompts (`new_board`, `design_review`, `prepare_fabrication`,
`cost_bom`) and four resources (`kicad://status`, `kicad://templates`,
`kicad://fab-capabilities`, `kicad://manufacturing-package`).

## Examples

What you ask, and the calls the assistant makes. File names are placeholders.

**Understand a circuit**

> What does this board do? Explain its supplies and its blocks.

```python
explain_circuit("amp.kicad_sch")            # supplies, blocks, buses, in sentences
explain_circuit("amp.kicad_sch", brief=True)  # its function and a short checklist
circuit_around("amp.kicad_sch", reference="U3")
find_parts("amp.kicad_sch", "current sense amplifier")
```

Each supply comes with its source, loads and decoupling. Regulators, crystals, shunts,
LEDs, switches, dividers and filters come with what drives them and their computed
values: feedback gain, divider ratio, cut-off frequency, LED current.

**Sum up your projects**

> Make a report of all the projects in this folder.

```python
batch = catalog_projects("C:/boards")  # REPORT.md
while batch["remaining"]:
    batch = catalog_projects("C:/boards")
```

Set the `PRODUCTION` text variable in a project (Board Setup > Text Variables) to mark it.

<img src="https://raw.githubusercontent.com/lucatib/kicad-mcp/main/docs/images/catalogs.png" alt="Project list and circuits by function" width="420">

See the [guide to the project and circuit catalogs](https://github.com/lucatib/kicad-mcp/blob/main/docs/catalogs.md).

**Reuse a circuit from an earlier project**

> Find a 5 V LDO. Show me the feedback network and make a draft I can review.

```python
batch = catalog_circuits("C:/boards")
while batch["remaining"]:
    batch = catalog_circuits("C:/boards")
hits = search_circuit_catalog("C:/boards", query="ldo", output_v=5)
if hits["matches"]:
    key = hits["results"][0]["id"]
    candidate = search_circuit_catalog("C:/boards", block_id=key)
    reuse_circuit_block("C:/boards", key, "C:/drafts/ldo5")
```

The selected folder gets its own `CATALOG.md` and `circuit_catalog.json`.
Run the command again when designs change, independently of the project report. Each candidate records
the source sheet, component values, footprints, connected pins and boundary nets.
The `firmware` list identifies directly connected MCU pins when known.
The voltage filter reads output net names. Verify the source, ratings, polarity
and firmware configuration before using a candidate.

After review, `add_catalog_block` adds a sheet to an existing project.
Use `net_map` to connect selected ports to global labels. Other nets get unique
names. Drafts use generic symbols. Check the returned net comparison, assign
footprints and review ERC before layout.

**Draw a circuit**

> Draw a 5 V regulator with its capacitors and a power LED, in two blocks.

```python
draw_circuit("amp.kicad_sch", [
    {"lib_id": "Regulator_Linear:L7805", "assignments": {"IN": "+12V", "GND": "GND", "OUT": "+5V"}, "block": "Power supply"},
    {"lib_id": "Device:C", "value": "100nF", "assignments": {"1": "+5V", "2": "GND"}, "block": "Power supply"},
    {"lib_id": "Device:R", "value": "1k", "assignments": {"1": "+5V", "2": "LED_A"}, "block": "Power LED"},
    {"lib_id": "Device:LED", "assignments": {"A": "LED_A", "K": "GND"}, "block": "Power LED"},
], notes=[{"text": "Green, 3 mA", "block": "Power LED"}])
```

One call places, connects and lays out every part, on larger paper if needed. The result counts
what would be hard to read: texts or parts on top of each other, parts drawn right to left.
`schematic_audit` gives the same list for any sheet, with KiCad's own picture of it.

**Make a schematic readable**

> Lay this sheet out in titled blocks: connector, MCU, CAN, power supply.

```python
auto_layout_schematic("amp.kicad_sch", mode="rails", apply=True, blocks=[
    {"title": "Connector", "parts": ["J1"]},
    {"title": "Power supply", "parts": ["U2", "C[1-4]"]},
])  # parts in no block go to "Other parts"
```

Each block is a titled frame: supplies up, ground down, its own nets drawn as wires.
KiCad checks that the netlist is unchanged before the file is saved.
[More on the layout](https://github.com/lucatib/kicad-mcp/blob/main/docs/advanced-design.md).

**Route a board and check it**

> Route this board with Freerouting, then check that JLCPCB can make it.

```python
route_board("amp.kicad_pcb", router="freerouting")
run_drc("amp.kicad_pcb", schematic_parity=True)
check_dfm("amp.kicad_pcb", fab="jlcpcb")
```

The default `router="grid"` is built in and follows the `.kicad_dru` rules;
Freerouting does better on dense boards.

**Parts, prices and production files**

> Choose in-stock LCSC parts, price 10 boards and make the JLCPCB files.

```python
assign_lcsc_parts("amp.kicad_sch")          # proposals; apply=True writes them
price_bom("amp.kicad_sch", boards=10)
export_manufacturing("amp.kicad_pcb", fab_house="jlcpcb")
```

Gerbers, drill, BOM, placement files, assembly drawings and a zip to upload.

**Read a datasheet in a few tokens**

> What are the RDS(on) and the maximum power of C534356?

```python
get_part_offers("C534356")                                # the main values, as LCSC lists them
read_datasheet("C534356", search="RDS(on)")               # only the lines that matter, with their page
read_datasheet("C534356", search="power dissipation")
read_datasheet("C534356", render=[7])                     # a page as a picture, for its curves
```

`read_datasheet` turns the PDF into compact text, a table row per line, so that the
assistant does not load the whole document. The search for the power returns, among other lines:

```text
page 3   Power dissipation  Ptot  -  -  38  W  TC=25 °C
         -  -  3.0  TA=25 °C, RTHJA=50 °C/W
```

| For this 12-page datasheet | Characters returned |
|---|---:|
| `search="power dissipation"` | about 800 |
| `search="RDS(on)"` | about 1,800 |
| The whole text | about 14,000 |

It takes an LCSC number, a link or a PDF file, and keeps what it has read in a cache.
Without `search` it returns the text page by page; `next_page` says where to go on.
The values are quoted, not interpreted: the assistant reads the number with its
conditions. A warning says when to look at the page itself: a scan, a character the PDF does
not name (`�`), or a datasheet that does not mention the part.
[More on datasheets](https://github.com/lucatib/kicad-mcp/blob/main/docs/manufacturing.md).

**Panelize for production**

> Panelize the board 2 by 3 with V-scores and check the panel files.

```python
export_manufacturing("amp.kicad_pcb", fab_house="jlcpcb",
                     panel={"layout": {"rows": 2, "cols": 3}, "cuts": {"type": "vcuts"}})
verify_panel_package("amp.kicad_pcb", "amp_rev1_fabrication.zip")
```

KiKit builds the panel; its Gerbers go into the same zip, V-score lines included.
A `kikit_panel.json` beside the board is used without asking.

**Judge how a supplier assembled the boards**

> Here are photos of 3 boards from the supplier: check them against the design and score the supplier.

```python
prepare_board_photos(["b1_front.jpg", "b1_back.jpg"], board_size_mm=[60, 100])
check_board_assembly("b1_prepared", "amp.kicad_pcb")   # missing, moved or turned parts
review_board_assembly("b1_prepared", "amp.kicad_pcb", supplier="Acme")
score_assembly_batch(["b1_report.json", "b2_report.json", "b3_report.json"])
```

Each board gets a report with a score and an annotated picture: polarity, bridges and
solder are checked against the design. Without the design, `compare_board_assemblies`
compares the boards with each other and points at the odd one out.

**What changed since the last commit**

> Compare the board with the last commit.

```python
diff_revisions("amp.kicad_pcb", old="HEAD")
```

**Firmware and schematic, both ways**

```mermaid
%%{init: {"theme": "base", "flowchart": {"curve": "basis", "nodeSpacing": 30, "rankSpacing": 45, "padding": 14}, "themeVariables": {"primaryColor": "#1e293b", "primaryTextColor": "#f8fafc", "primaryBorderColor": "#475569", "lineColor": "#94a3b8", "textColor": "#94a3b8", "edgeLabelBackground": "#0f172a", "clusterBkg": "#0f172a", "clusterBorder": "#334155", "fontSize": "15px"}}}%%
flowchart LR
    subgraph bg [" "]
        direction LR
        subgraph s2f [" Schematic to firmware "]
            direction LR
            sch2("Schematic<br>MCU and its nets") ==>|generate| pins("Pin definitions<br>Arduino · ESP32<br>MicroPython · STM32<br>Zephyr · Cortex-M")
            sch2 ==>|generate| test("Test programs<br>for each peripheral")
        end
        subgraph f2s [" Firmware to schematic "]
            direction LR
            fw(["Firmware source<br>Arduino · CubeMX<br>SDK macros"]) ==>|read pins| map("Pin map")
            map ==>|draw| sch("Schematic<br>MCU and its nets")
        end
    end
    style bg fill:#0f172a,stroke:#0f172a
    classDef src fill:#334155,stroke:#64748b,color:#e2e8f0,stroke-dasharray:4 3
    classDef design fill:#1e3a8a,stroke:#3b82f6,color:#eff6ff,stroke-width:2px
    classDef layout fill:#134e4a,stroke:#14b8a6,color:#f0fdfa,stroke-width:2px
    classDef make fill:#3b0764,stroke:#a855f7,color:#faf5ff,stroke-width:2px
    classDef check fill:#78350f,stroke:#f59e0b,color:#fffbeb,stroke-width:2px
    class fw src
    class map,sch,sch2 design
    class pins,test make
    click fw "https://github.com/lucatib/kicad-mcp/blob/main/docs/firmware-peripherals.md"
    click map "https://github.com/lucatib/kicad-mcp/blob/main/docs/firmware-peripherals.md"
    click sch "https://github.com/lucatib/kicad-mcp/blob/main/docs/firmware-peripherals.md"
    click pins "https://github.com/lucatib/kicad-mcp/blob/main/docs/firmware-peripherals.md"
    click test "https://github.com/lucatib/kicad-mcp/blob/main/docs/firmware-peripherals.md"
    click sch2 "https://github.com/lucatib/kicad-mcp/blob/main/docs/firmware-peripherals.md"
```

Tools: [Firmware](#firmware)

> Give me the Arduino pin definitions for U1.

```python
generate_firmware_pinout("amp.kicad_sch", "U1", "arduino")
```

**OrCAD Capture and Layout to KiCad**

> Convert `motor.DSN` and its Layout board `motor.MAX` to KiCad.

```python
import_orcad("C:/old/motor.DSN", board="C:/old/motor.MAX")
```

One KiCad project with schematic and board, no OrCAD needed. The nets are compared with
Capture's own, pin by pin: `aligned` says whether they all match.

**Altium to KiCad**

> Convert this Altium folder and tell me where schematic and board disagree.

```python
import_altium("C:/old/inverter")            # .PrjPcb, .SchDoc and .PcbDoc
```

Schematic and board come out linked, with designators unchanged. What the Altium files
disagree on is listed in `source_disagreements`, not silently fixed.

**An Eagle or EasyEDA project**

> Convert this Eagle design to KiCad, schematic and board together.

```python
import_eagle("C:/old/driver.sch")           # takes driver.brd beside it
import_easyeda("C:/old/SCH_driver.json")    # EasyEDA Standard; takes the board in the same folder
```

The footprints come out linked to their symbols, and the nets of schematic and board are compared.

**A board without its schematic: Eagle, EasyEDA, PADS or Allegro**

> Convert this board to KiCad and check that no connection was lost.

```python
import_board("C:/old/panel.brd")            # also EasyEDA .json or .epro, PADS .asc, Allegro .brd
```

KiCad's own readers convert the board. For Eagle 6 and later, EasyEDA Standard and PADS, the pads
each net joins are compared with the source: `aligned` says whether they all match. Allegro and
EasyEDA Pro are not tested on real boards yet:
[reports and samples are welcome](https://github.com/lucatib/kicad-mcp/issues/new).

**A schematic that exists only as a PDF or a picture**

> Rebuild this PDF schematic as a KiCad project.

```python
import_pdf("C:/old/psu.pdf")                # printed by a CAD program
import_pdf_image("C:/old/psu_scan.pdf")     # a scan
import_image("C:/old/psu.png")              # a screenshot or picture
```

**From a real board without documentation to a KiCad project**

```mermaid
%%{init: {"theme": "base", "flowchart": {"curve": "basis", "nodeSpacing": 30, "rankSpacing": 45, "padding": 14}, "themeVariables": {"primaryColor": "#1e293b", "primaryTextColor": "#f8fafc", "primaryBorderColor": "#475569", "lineColor": "#94a3b8", "textColor": "#94a3b8", "edgeLabelBackground": "#0f172a", "clusterBkg": "#0f172a", "clusterBorder": "#334155", "fontSize": "15px"}}}%%
flowchart LR
    subgraph bg [" "]
        direction LR
        scan(["Phone camera<br>live or photos"]) ==> prep("Squared and<br>lined-up faces")
        prep ==> model("Board model<br>parts and connections")
        meter(["Multimeter<br>continuity table"]) ==> model
        model ==> left{{"What is left<br>to measure"}}
        left -.->|measure| model
        left ==> proj("KiCad project<br>guesses marked")
    end
    classDef src fill:#334155,stroke:#64748b,color:#e2e8f0,stroke-dasharray:4 3
    classDef design fill:#1e3a8a,stroke:#3b82f6,color:#eff6ff,stroke-width:2px
    classDef layout fill:#134e4a,stroke:#14b8a6,color:#f0fdfa,stroke-width:2px
    classDef make fill:#3b0764,stroke:#a855f7,color:#faf5ff,stroke-width:2px
    classDef check fill:#78350f,stroke:#f59e0b,color:#fffbeb,stroke-width:2px
    style bg fill:#0f172a,stroke:#0f172a
    class scan,meter src
    class prep,model design
    class left check
    class proj layout
    click scan "https://github.com/lucatib/kicad-mcp#undocumented-boards"
    click prep "https://github.com/lucatib/kicad-mcp#undocumented-boards"
    click model "https://github.com/lucatib/kicad-mcp#undocumented-boards"
    click meter "https://github.com/lucatib/kicad-mcp#undocumented-boards"
    click left "https://github.com/lucatib/kicad-mcp#undocumented-boards"
    click proj "https://github.com/lucatib/kicad-mcp/blob/main/docs/undocumented-boards.md"
```

Tools: [Undocumented boards](#undocumented-boards) · guide:
[photographing and modelling a real board](https://github.com/lucatib/kicad-mcp/blob/main/docs/undocumented-boards.md)

**From a real board to what it does, and its firmware**

```mermaid
%%{init: {"theme": "base", "flowchart": {"curve": "basis", "nodeSpacing": 30, "rankSpacing": 45, "padding": 14}, "themeVariables": {"primaryColor": "#1e293b", "primaryTextColor": "#f8fafc", "primaryBorderColor": "#475569", "lineColor": "#94a3b8", "textColor": "#94a3b8", "edgeLabelBackground": "#0f172a", "clusterBkg": "#0f172a", "clusterBorder": "#334155", "fontSize": "15px"}}}%%
flowchart LR
    subgraph bg [" "]
        direction LR
        board(["Real board<br>phone photos · multimeter"]) ==>|record| model("Board model<br>parts and connections")
        model ==>|draw| sch("Schematic<br>KiCad project")
        sch ==>|explain| exp{{"Circuit explained<br>supplies · blocks · buses"}}
        exp ==>|generate| fw("C firmware<br>pin definitions · test programs")
    end
    classDef src fill:#334155,stroke:#64748b,color:#e2e8f0,stroke-dasharray:4 3
    classDef design fill:#1e3a8a,stroke:#3b82f6,color:#eff6ff,stroke-width:2px
    classDef layout fill:#134e4a,stroke:#14b8a6,color:#f0fdfa,stroke-width:2px
    classDef make fill:#3b0764,stroke:#a855f7,color:#faf5ff,stroke-width:2px
    classDef check fill:#78350f,stroke:#f59e0b,color:#fffbeb,stroke-width:2px
    style bg fill:#0f172a,stroke:#0f172a
    class board src
    class model,sch design
    class exp check
    class fw make
    click board "https://github.com/lucatib/kicad-mcp#undocumented-boards"
    click model "https://github.com/lucatib/kicad-mcp#undocumented-boards"
    click sch "https://github.com/lucatib/kicad-mcp#schematics"
    click exp "https://github.com/lucatib/kicad-mcp/blob/main/docs/advanced-design.md"
    click fw "https://github.com/lucatib/kicad-mcp/blob/main/docs/firmware-peripherals.md"
```

The schematic drawn from the board model is read like any other:
`explain_circuit` says what each block does, and what it leaves as a guess is worth
measuring again. From the same schematic, the MCU's pin definitions and a C test
program for each peripheral are generated.

**From phone photos and a multimeter to a schematic**

> Square these photos, add my measurements and draw what we know so far.

```python
prepare_board_photos(["front.jpg", "back.jpg"], board_size_mm=[60, 100])
import_continuity_table("measurements.csv", "board_model.json")
generate_schematic_from_model("board_model.json")
```

[A real CAN box without documentation](https://github.com/lucatib/kicad-mcp/blob/main/examples/raise_fd10/README.md): both
faces squared and lined up. In the schematic, whatever is still a guess is marked
for checking.

<img src="https://raw.githubusercontent.com/lucatib/kicad-mcp/main/examples/raise_fd10/prepared.jpg" alt="Front and back of a CAN board, squared and lined up" width="420">

**Photograph a real board, live from a phone**

> Start a board scan, I'll use my phone.

```python
start_board_scan("C:/boards/can")           # shows a QR code: scan it with PWA Camera
capture_board_face(session_id, "front")     # the whole face: the sharpest of 5 fresh frames
review_board_face(session_id, candidate_id, accept=True)
guide_board_face(session_id, "front", wait_s=20)   # move the phone close over the board: it grabs by itself
combine_board_photos(files, "front-detail.png", onto=reference, detail=2)   # one detailed picture
```

[PWA Camera](https://github.com/lucatib/pwa-camera) is a web page for iPhone and Android: nothing to
install, nothing to type ([example: launch the camera](https://lucatib.github.io/pwa-camera/), on a phone).
Scan the QR code, photograph the front and the back, then
`stop_board_scan(session_id)`. It needs `install_phone_relay` once (Windows, macOS, Linux) and the
internet. For tracks and markings close up, `guide_board_face` saves every sharp close-up of board
not yet covered while the phone moves, with no review per shot, and the phone's screen shows which
way to go next. Hold the phone close (about 8 cm on a 41 x 63 mm board). `combine_board_photos` then
puts the close-ups on the whole picture; tall parts can come out doubled there
([more](https://github.com/lucatib/kicad-mcp/blob/main/docs/undocumented-boards.md#close-ups-grabbed-while-the-phone-moves)).
On one network the video goes straight to the computer; from another one, or on mobile
data, it comes through a tunnel (srv.us, or localhost.run), opened with the system's `ssh`: no account.

```mermaid
%%{init: {"theme": "base", "flowchart": {"nodeSpacing": 25, "rankSpacing": 30, "padding": 6}, "themeVariables": {"primaryColor": "#1e293b", "primaryTextColor": "#f8fafc", "primaryBorderColor": "#475569", "lineColor": "#94a3b8", "textColor": "#94a3b8", "edgeLabelBackground": "#0f172a", "clusterBkg": "#0f172a", "clusterBorder": "#334155"}}}%%
flowchart LR
    mcp("kicad-mcp: start_board_scan<br>opens tunnel, shows QR")
    cam("PWA Camera<br>on the phone")
    tunnel("SSH tunnel<br>srv.us")
    relay("MediaMTX")
    mcp -->|"QR code"| cam
    cam -.->|"connection, or video from another network"| tunnel -.-> relay
    cam ==>|"video"| relay
    relay --> ffmpeg("FFmpeg") --> photo("Board photos")
    classDef ours fill:#1e3a8a,stroke:#3b82f6,color:#eff6ff,stroke-width:2px
    class mcp,cam ours
    click mcp "https://github.com/lucatib/kicad-mcp#undocumented-boards"
    click cam "https://github.com/lucatib/pwa-camera"
    click tunnel "https://docs.srv.us/"
    click relay "https://mediamtx.org/"
    click ffmpeg "https://ffmpeg.org/"
    click photo "https://github.com/lucatib/kicad-mcp/blob/main/docs/undocumented-boards.md"
```

As an alternative, stream with an RTMP app (AnyCamera on iPhone, Larix Broadcaster on Android):
pass `camera_source="rtmp"` and type the returned `destination` into the app.
[Phone, light and focus settings](https://github.com/lucatib/kicad-mcp/blob/main/docs/undocumented-boards.md).

## Install

You need KiCad 10 and [uv](https://docs.astral.sh/uv/getting-started/installation/).
Run this once:

```powershell
uvx qbtapp-kicad-mcp doctor
```

It finds KiCad, prepares an environment on KiCad's own Python, the only one that can
load `pcbnew`, and checks the setup, with a remedy for each failure. The first run
downloads the packages and can take a minute. Then add the server to your client:

```json
{
  "mcpServers": {
    "kicad": {
      "command": "uvx",
      "args": ["qbtapp-kicad-mcp"]
    }
  }
}
```

Verified with KiCad 10.0.6, 10.0.7, 10.0.8 and 10.0.9.

- **KiCad somewhere else:** set `KICAD_MCP_KICAD_ROOT` to the folder that contains
  `bin`. Flatpak and AppImage builds are not supported.
- **Pictures and scans:** `import_image`, `import_pdf_image` and board photography
  need `uvx "qbtapp-kicad-mcp[image]"` (Python 3.12 or older: add `--python 3.12`).
- **Update:** `uvx qbtapp-kicad-mcp@latest doctor`, then reconnect the server.
- **Already installed from a checkout:** it keeps working; to switch, put `uvx qbtapp-kicad-mcp` in the client instead of it, never both.
- **Fewer tokens:** add `"--compact"` to `args` for clients that load every tool at
  the start.
- **HTTP, OAuth and access limits:** see [Running the server](https://github.com/lucatib/kicad-mcp/blob/main/docs/server.md).

### From a checkout

To work on the server, build the environment yourself from KiCad's Python:

| Platform | KiCad's Python |
|---|---|
| Windows, all users | `C:\Program Files\KiCad\10.0\bin\python.exe` |
| Windows, only me | `%LOCALAPPDATA%\Programs\KiCad\10.0\bin\python.exe` |
| Linux (distro package or PPA) | `/usr/bin/python3` (check `python3 -c "import pcbnew"`) |
| macOS | `/Applications/KiCad/KiCad.app/Contents/Frameworks/Python.framework/Versions/Current/bin/python3` |

```powershell
git clone https://github.com/lucatib/kicad-mcp.git
cd kicad-mcp
& "C:\Program Files\KiCad\10.0\bin\python.exe" -m venv --system-site-packages .venv
.venv\Scripts\python.exe -m pip install -e ".[dev,image]"
.venv\Scripts\python.exe -m kicad_mcp doctor
```

The client's `command` is then that `python.exe`, with `"args": ["-m", "kicad_mcp"]`.
On Linux and macOS use `.venv/bin/python`.

## Before you start

- **Live boards** need KiCad running, with the PCB editor opened from the project
  manager. Everything else works on saved files.
- **Save in KiCad first.** After a tool edits a file KiCad has open, use
  File > Revert and don't save first, or KiCad overwrites the change.
- **`run_kicad_script` runs any Python with your privileges.** Use it only with
  files you trust. It is off over HTTP by default.
- **Checks are screening aids.** Review the results before you order boards.

## Documentation

| Guide | Covers |
|---|---|
| [Working on a design](https://github.com/lucatib/kicad-mcp/blob/main/docs/workflow.md) | checkpoints, placement, questions, routing, live and file edits |
| [Project and circuit catalogs](https://github.com/lucatib/kicad-mcp/blob/main/docs/catalogs.md) | list a folder of projects, find circuits and use them again |
| [Checks, parts and manufacturing](https://github.com/lucatib/kicad-mcp/blob/main/docs/manufacturing.md) | DFM, SPICE, datasheet pins, distributors, production package |
| [Importing designs](https://github.com/lucatib/kicad-mcp/blob/main/docs/importing.md) | PDF, pictures, OrCAD, existing projects |
| [Altium 3D import](https://github.com/lucatib/kicad-mcp/blob/main/docs/altium-3d.md) | 3D models from Altium boards |
| [Iterative design](https://github.com/lucatib/kicad-mcp/blob/main/docs/advanced-design.md) | optimisation, repair, circuit and physical checks |
| [Firmware](https://github.com/lucatib/kicad-mcp/blob/main/docs/firmware-peripherals.md) | pinouts, test programs, Cortex-M |
| [Undocumented boards](https://github.com/lucatib/kicad-mcp/blob/main/docs/undocumented-boards.md) | phone photographs, modelling a real board |
| [Running the server](https://github.com/lucatib/kicad-mcp/blob/main/docs/server.md) | compact catalogue, HTTP, OAuth, access limits |

## Tools by category

### Projects and environment

16 tools. Start a project, check the setup, and keep or compare versions.

- **Environment (6):** `kicad_status`, `enable_dialogs`, `install_freerouting`, `install_phone_relay`, `search_tools`, `run_kicad_script`
- **Projects (4):** `list_project_templates`, `create_project`, `design_from_requirements`, `find_project_files`
- **Checkpoints and revisions (6):** `create_checkpoint`, `list_checkpoints`, `compare_checkpoints`, `restore_checkpoint`, `project_checkpoint`, `diff_revisions`

More: [Working on a design](https://github.com/lucatib/kicad-mcp/blob/main/docs/workflow.md)

### Schematics

34 tools. Read, edit and tidy schematics and reuse circuits across projects.

- **Read and ask (9):** `open_schematic`, `list_schematic_symbols`, `schematic_netlist`, `schematic_pin_map`, `find_parts`, `circuit_around`, `list_variants`, `explain_circuit`, `identify_circuit_blocks`
- **Edit (15):** `draw_circuit`, `add_symbol_to_schematic`, `change_symbols`, `add_hierarchical_sheet`, `annotate_schematic`, `label_pins`, `rename_labels`, `set_symbol_fields`, `mark_pins_unused`, `rewire_power_symbol`, `add_decoupling_capacitors`, `remove_symbols`, `disconnect_pins`, `edit_notes`, `set_title_block`
- **Tidy the drawing (6):** `schematic_audit`, `redraw_nets`, `move_symbols`, `move_symbol_fields`, `route_nets`, `auto_layout_schematic`
- **Circuit catalog (4):** `catalog_circuits`, `search_circuit_catalog`, `reuse_circuit_block`, `add_catalog_block`

More: [Working on a design](https://github.com/lucatib/kicad-mcp/blob/main/docs/workflow.md), [Iterative design](https://github.com/lucatib/kicad-mcp/blob/main/docs/advanced-design.md)

### Circuit checks and simulation

8 tools. ERC, expected connections, voltage levels, power and SPICE.

- **Rules and connections (5):** `run_erc`, `auto_fix_erc`, `validate_circuit`, `check_missing_components`, `check_voltage_compatibility`
- **Calculate and simulate (3):** `simulate_spice`, `calculate_component_values`, `power_budget`

More: [Iterative design](https://github.com/lucatib/kicad-mcp/blob/main/docs/advanced-design.md), [Checks, parts and manufacturing](https://github.com/lucatib/kicad-mcp/blob/main/docs/manufacturing.md)

### Symbol and footprint libraries

9 tools. Find or create symbols and footprints, and check them against the datasheet.

- **Symbols (4):** `list_symbol_libraries`, `search_symbols`, `get_symbol_pins`, `create_library_symbol`
- **Footprints (3):** `search_footprints`, `get_library_footprint`, `create_library_footprint`
- **Datasheets (2):** `read_datasheet`, `check_datasheet_pins`

More: [Checks, parts and manufacturing](https://github.com/lucatib/kicad-mcp/blob/main/docs/manufacturing.md)

### Boards

25 tools. Read a live or saved board, set its outline and place parts.

- **Read (13):** `get_board_summary`, `list_footprints`, `get_footprint`, `list_nets`, `get_layers`, `get_stackup`, `list_tracks_vias`, `list_zones`, `list_board_shapes`, `get_selection`, `view_pcb_net`, `board_statistics`, `render_pcb_3d`
- **Outline, rules and graphics (6):** `update_board_from_schematic`, `set_board_outline`, `extend_board`, `set_net_classes`, `add_board_text`, `add_board_graphics`
- **Placement (4):** `place_footprints`, `add_board_footprint`, `auto_place_components`, `compare_placement`
- **Test points (2):** `generate_test_points`, `place_bottom_test_points`

More: [Working on a design](https://github.com/lucatib/kicad-mcp/blob/main/docs/workflow.md), [Iterative design](https://github.com/lucatib/kicad-mcp/blob/main/docs/advanced-design.md)

### Routing and copper

16 tools. Autorouting, differential pairs, zones, vias and teardrops.

- **Routing (6):** `route_board`, `unroute_board`, `add_tracks`, `route_differential_pair`, `tune_length`, `optimize_routing`
- **Zones and ground (5):** `add_zone`, `fill_zones`, `remove_zones`, `add_rule_area`, `optimize_ground_plane`
- **Vias and teardrops (5):** `add_thermal_vias`, `via_stitching`, `via_fencing`, `add_teardrops`, `remove_teardrops`

More: [Working on a design](https://github.com/lucatib/kicad-mcp/blob/main/docs/workflow.md), [Iterative design](https://github.com/lucatib/kicad-mcp/blob/main/docs/advanced-design.md)

### Board checks and analysis

20 tools. DRC, fab limits, signals, heat and mechanical fit.

- **Rules and review (9):** `run_drc`, `accept_drc_violations`, `auto_fix_drc`, `check_dfm`, `validate_board_outline`, `check_creepage_clearance`, `design_review`, `suggest_improvements`, `auto_design_optimize`
- **Signals and power (7):** `calculate_impedance`, `trace_current`, `net_lengths`, `analyze_return_paths`, `check_differential_pairs`, `check_decoupling`, `check_emi_emc`
- **Thermal and mechanical (4):** `analyze_thermal`, `thermal_map`, `check_3d_collisions`, `import_step_enclosure`

More: [Iterative design](https://github.com/lucatib/kicad-mcp/blob/main/docs/advanced-design.md), [Checks, parts and manufacturing](https://github.com/lucatib/kicad-mcp/blob/main/docs/manufacturing.md)

### Parts and cost

7 tools. Real parts with stock and prices, from LCSC and other distributors.

- **Find parts (4):** `search_parts`, `get_part_offers`, `find_equivalent_parts`, `import_lcsc_part`
- **BOM cost (3):** `assign_lcsc_parts`, `price_bom`, `optimize_bom`

More: [Checks, parts and manufacturing](https://github.com/lucatib/kicad-mcp/blob/main/docs/manufacturing.md)

### Manufacturing and export

14 tools. The complete production package, one file at a time, and a check of the boards that come back, with a score per board and per supplier.

- **Production package (3):** `export_manufacturing`, `verify_manufacturing_package`, `verify_panel_package`
- **Single exports (7):** `export_pcb`, `export_schematic`, `export_netlist`, `export_bom`, `interactive_bom`, `generate_documentation`, `catalog_projects`
- **Assembled boards (4):** `check_board_assembly`, `review_board_assembly`, `compare_board_assemblies`, `score_assembly_batch`

More: [Checks, parts and manufacturing](https://github.com/lucatib/kicad-mcp/blob/main/docs/manufacturing.md)

### Import

9 tools. Bring in Altium, OrCAD, Eagle, EasyEDA and Multisim designs, Eagle, EasyEDA, PADS and Allegro boards, and PDF or picture schematics.

- **CAD files (6):** `import_altium`, `import_orcad`, `import_eagle`, `import_easyeda`, `import_multisim`, `import_board`
- **PDFs and pictures (3):** `import_pdf`, `import_image`, `import_pdf_image`

More: [Importing designs](https://github.com/lucatib/kicad-mcp/blob/main/docs/importing.md), [Altium 3D import](https://github.com/lucatib/kicad-mcp/blob/main/docs/altium-3d.md)

### Firmware

5 tools. Go from a pin map to a schematic and back, and generate test programs.

- **Pinouts (4):** `extract_firmware_pinout`, `create_pinout_schematic`, `create_firmware_schematic`, `generate_firmware_pinout`
- **Test programs (1):** `generate_peripheral_firmware`

More: [Firmware](https://github.com/lucatib/kicad-mcp/blob/main/docs/firmware-peripherals.md)

### Undocumented boards

18 tools. Go from photographs of a real board to its schematic and board, led step by step.

- **Phone photographs (7):** `board_scan_guide`, `start_board_scan`, `board_scan_status`, `capture_board_face`, `review_board_face`, `guide_board_face`, `stop_board_scan`
- **Board model (11):** `next_board_step`, `combine_board_photos`, `prepare_board_photos`, `trace_board_tracks`, `view_board_photo`, `propose_connections_from_photo`, `update_board_model`, `import_continuity_table`, `check_board_model`, `generate_schematic_from_model`, `generate_board_from_model`

More: [Undocumented boards](https://github.com/lucatib/kicad-mcp/blob/main/docs/undocumented-boards.md)

## Contributing

Have a Mac or Linux machine, a phone and a spare board?
[Try live board capture and share your results](https://github.com/lucatib/kicad-mcp/issues/18).
Even a short report confirming that the preview and saved photo worked helps.
You can keep your board photos private.

For other problems, [open an issue](https://github.com/lucatib/kicad-mcp/issues/new)
with your OS, KiCad and server versions, the steps you took and what you expected.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest -q
```

`requires_kicad` tests need a KiCad install. `slow` tests are skipped by default:
`-m slow` runs only them, `-m ""` runs everything.

## Releasing

Set the new version in `pyproject.toml`, `server.json` (twice) and
`src/kicad_mcp/server.py`, then publish a GitHub release tagged `v<version>`.
`.github/workflows/publish.yml` uploads it to PyPI and the MCP Registry.

## License

MIT
