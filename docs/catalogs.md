# Project and circuit catalogs

Two lists of a folder of KiCad projects: what each board is, and which circuits
in them can be used again. They are independent: make either one, or both.

<img src="images/catalogs.png" alt="Project list with a picture and a summary of each board, and a table of circuits by function" width="620">

*Made from KiCad's demo projects; pictures and entries shortened.*

| | Projects | Circuits |
|---|---|---|
| Tool | `catalog_projects` | `catalog_circuits` |
| Writes | `REPORT.md`, `report_images/` | `CATALOG.md`, `circuit_catalog.json` |
| One entry per | project | circuit block, under its function |
| Shows | purpose, supplies, inputs, outputs, buses, 3D view (without a board, the fullest page of the schematic) | parts and values, output voltage, external nets, MCU pins |
| Use it to | find a board | find a circuit and copy it |

## 1. Make the lists

> Catalog the projects in C:/boards, and the circuits in them.

```python
batch = catalog_projects("C:/boards")
while batch["remaining"]:
    batch = catalog_projects("C:/boards")

batch = catalog_circuits("C:/boards")
while batch["remaining"]:
    batch = catalog_circuits("C:/boards")
```

Each call reads up to `limit` projects (20). Run them again after a design changes:
only new and changed projects are read. To rebuild everything pass `refresh=True`
on the first call only.

In a project's Board Setup > Text Variables, `PRODUCTION` marks it as in production
and `PANEL` overrides the panel found in its folder.

## 2. Find a circuit

> Find a 5 V LDO in my old projects.

```python
hits = search_circuit_catalog("C:/boards", query="ldo", output_v=5)
search_circuit_catalog("C:/boards", block_id=hits["results"][0]["id"])   # its parts, pins and nets
```

`query` takes a function such as `ldo`, `switching`, `mosfet`, `optocoupler`,
`optotriac`, `triac`, `transformer`, `pwm`, `adc_zener`, `multiplexer` or `bus`.
The voltage is read from the name of the output net: a net called `VCC` has none.

## 3. Use it again

```python
reuse_circuit_block("C:/boards", block_id, "C:/drafts/ldo5")             # a new draft to review
add_catalog_block("C:/boards", block_id, "C:/new/new.kicad_pro",
                  net_map={"+5V": "+5V", "GND": "GND"})                   # a new sheet in a project
```

`net_map` joins the block's external nets to the project's global labels. The other
nets get unique names.

## Before you rely on a block

Blocks are recognised from references, values and wiring, so treat them as candidates:

- open the source schematic, linked in every row, and check values, ratings, polarity and isolation;
- drafts use generic symbols: assign symbols and footprints, then run ERC;
- MCU pins show what is wired, not how the firmware sets them;
- a row marked **check the import** comes from a project whose schematic and board disagreed when imported.
