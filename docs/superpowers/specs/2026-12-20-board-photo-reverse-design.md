# Board photo reverse: from photos and measurements to a KiCad schematic

Status: the board model and its validation are implemented in
`src/kicad_mcp/board_model.py` (tools `update_board_model`, `check_board_model`),
the continuity table in `src/kicad_mcp/continuity.py` (`import_continuity_table`),
the schematic in `src/kicad_mcp/model_schematic.py` (`generate_schematic_from_model`),
photo preparation in `src/kicad_mcp/board_photos.py` (`prepare_board_photos`),
and live capture in `src/kicad_mcp/board_scan.py`. The rest is a draft; its names
and module paths are proposals.

## Intent

Boards without documentation (a car-radio interface box, a cheap module, a
repaired unit) are reverse engineered from photos and a multimeter. A photo shows
the parts and the copper on the outer layers; it does not show inner layers, or
tracks under parts, so a netlist read from pictures is a set of guesses. The tools
below keep guesses and facts apart: photos give hypotheses, measurements give
facts, and the schematic shows which is which.

## Goals

- One board model (JSON) holding parts, pins and connections, each with a status
  (`confirmed` or `hypothesis`), a source (`photo`, `continuity`) and a confidence.
- `import_continuity_table`: read a continuity table (markdown or CSV) into the model.
  Measurements always override photo hypotheses; conflicts are reported, never
  resolved silently.
- `generate_schematic_from_model`: write a KiCad project from the model, grouped by
  function, with unconfirmed connections and unconfirmed parts visibly marked.
- `prepare_board_photos`: deskew and scale front and back photos, cut tiles around
  parts and connectors, and return them with the JSON shape the calling AI fills in
  (the fallback pattern of `import_image`).
- `propose_connections_from_photo`: check tracks the AI read on the aligned front and
  back photos, and keep those that hold as `hypothesis` connections.

## Non-goals

- Boards with four or more layers from photos alone (the tool refuses and says why).
- Any delayering, X-ray or desoldering workflow.
- Footprint-accurate PCB reconstruction in the first version; the schematic is the target.
- Changing `import_image`, `import_pdf_image` or `import_pdf`. They read drawn
  schematics, not photos of boards.

## Anti-goals

- A schematic that looks complete but is wired from guesses without saying so. Every
  hypothesis is drawn in a distinct colour with a `?` label, every part without a
  confirmed part number carries a visible `Verify` field, and the report counts both.
- Photo guesses outranking a multimeter reading.
- Dependencies that need a separate system install.

## Approaches

- A. Full computer vision: segment copper, rebuild nets, identify parts. Weak on
  glare, solder mask colour, inner layers; hard to verify.
- B. The calling AI reads the photos and the tester table; the server validates,
  stores and writes. Robust, repeatable, honest about confidence; needs a human
  with a tester.
- **C (chosen): B first, A later** as a source of `hypothesis` connections only.

## Design

### Board model (`board_model.json`)

- `board`: outline in mm, layers known, `scale_mm_per_px` per photo.
- `parts[]`: `ref`, `package`, `position_mm`, `rotation`, `marking_raw`,
  `candidates[]` (`mpn`, `description`, `confidence`), `confirmed_mpn` (null until confirmed).
- `pins[]`: `ref`, `pin`, `net` (null if unknown).
- `connections[]`: `a`, `b` as `ref.pin` or `connector.row.column`, `status`,
  `source`, `confidence`, optional `evidence` (photo name and pixel box).
- `notes[]`: free text with a photo reference.

A connector position is the pin `row.column` of its part, so every end is
`ref.pin` with the pin after the first dot. The model is validated before each
write and on `check_board_model`. Errors: wrong fields or values, unknown refs,
duplicate pins or connections, a photo marked as confirming, measurements that
join two net names. Warnings: a hypothesis that joins two net names, a net name
no connection supports, more than two layers. A model with errors is not written.

### `import_continuity_table`

Input: the table and the model path. Accepted columns: position, connected to,
rest voltage, notes. Output: updated model, a list of `conflicts` (photo against
tester), `unresolved` positions, and `confirmed_count`. A position written twice
with different targets is a conflict, and neither is applied. Markdown and CSV
are both read. A photo hypothesis on a measured position is dropped, with a note,
unless the measurements bear it out; positions that name the same net are joined;
`NC` marks a pin as open; an earlier measurement that disagrees is kept.

### `generate_schematic_from_model`

Input: model path, `group_by_function`, output directory. Output: a KiCad project
written with the same helpers `import_pdf` uses for sheets, library, project and
netlist check (to be factored out, as the image-import design did), plus
`board_report.json` with `unconfirmed_connections`, `unconfirmed_parts`,
`unmeasured_pins`, `not_drawn` and `joined_by_name_only`. Parts are grouped by their
`function` field. ERC runs on the result; `schematic_audit` does not, since the sheet
is joined by labels and has no wires to judge.

### Live photographic scanning

Support live camera acquisition on macOS, Linux and Windows. Let the operator
start a preview, select the board face, capture a still at full resolution,
review or retake it and stop the session. Pass the accepted front and back
images and a known reference length to `prepare_board_photos`. Keep static
file input available independently of camera access.

The capture protocol is still open. On each desktop OS, verify preview,
capture of both faces, recovery after disconnection and camera release on
stop or cancellation. A failed capture must preserve previously accepted images.

### `prepare_board_photos`

Input: front and back photos, a known length for scale (for example a connector
pitch) or the board's size, the corners when they cannot be found. Output: rectified
images, the back seen through the front, a grid of tiles and one around every part the
model places (packages are not detected), and
`needs_reading`: the JSON shape for `parts[]` and `connections[]` the AI fills in.
Rejects photos that are too tilted, blurred or glared, with the reason.

### `propose_connections_from_photo`

Finding the tracks without help was tried on the Raise board and dropped: it found
none of 11 measured connections and joined neighbouring pins. So the AI reads a
route on `view_board_photo` (enlarged, grid in mm) and the tool checks it: copper
without a gap all along, a via in the same place on both faces at each change of
face. Routes that hold become `hypothesis` connections with a confidence; under a
part, under print or across a gap they are refused with the place. Refuses boards
the model says have more than two layers; it does not estimate the layer count.

## Implementation order

1. Board model and its validation (done).
2. `import_continuity_table` and `generate_schematic_from_model` (done).
3. `prepare_board_photos` (done; tried on a real board, `examples/raise_fd10`).
4. Live photographic scanning (done; macOS and Linux acceptance runs open).
5. `propose_connections_from_photo` (done, with `view_board_photo`).

## Testing

- Fixture: a small hand-written model with known parts and connections; generated
  schematic must pass the netlist check and show the markers.
- Conflict handling: photo against tester on the same pin, tester wins, conflict listed.
- Reference case: a Raise `FD_NE(L)05` CAN interface board (SIT1044T transceiver, a
  QFP-48 MCU, two JRC 4558D, a 4052 multiplexer, a 2x10 and a 2x8 connector).
  Expected: the CAN block has CANH, CANL, TXD, RXD and STB confirmed once the
  continuity table is filled in.

## Open questions

- Photo quality: reflections spread over a face and dark areas are not reported.
- Corners of a blue board with dense silkscreen, or on a blue background, are not found.
- Alignment of the two faces on boards with few through-holes.
- Whether the model should be a KiCad project file instead of a separate JSON.
