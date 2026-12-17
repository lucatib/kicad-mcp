# Datasheet pin check: `check_datasheet_pins`

## Intent

A wrong symbol or footprint pinout is a board respin: a library symbol with
two pins swapped passes ERC, DRC and parity. This tool reads the pin table in
the part's datasheet PDF and compares it with the symbol's pins and the
footprint's pads.

## Goals

- `check_datasheet_pins(schematic=..., reference=...)` or `(lib_id=..., footprint=...)`.
- Datasheet from `datasheet` (local PDF or http(s) URL), else the symbol's
  Datasheet field, else the datasheet of its LCSC part.
- Report per pin: name differs, swapped with another pin, missing from the
  symbol, not in the datasheet; footprint pads with no datasheet pin and the
  reverse.
- Choose the datasheet pinout that fits (several packages per datasheet):
  `package` hint, else the footprint name, else the best name agreement.

## Non-goals

- Pinout drawings without a table, scanned datasheets (no OCR here).
- Electrical types (I/O, power) and pin functions beyond the name.
- Editing the symbol: the report says what is wrong; fixing is the user's call.

## Anti-goals

- Saying "match" on a table it did not really read: a pinout needs at least
  three rows, and `verdict` is `no_pin_table` when none was found.
- Fetching anything over HTTP/SSE that is not a public address.

## Design

`src/kicad_mcp/datasheet.py`, on `pdf/reader.py`'s positioned text.

1. **Tables.** A header cell that names pins ("Pin name", "Pad name", "Name",
   "Symbol", "Signal") whose column below holds mostly non-numbers. Its column
   runs halfway to the header cells left and right of it (rotated package
   names included). Number columns: aligned columns of pin numbers (`7`,
   `3, 9`, `4-6`, BGA balls `A2`, `-` for absent) under a header cell; each
   is one pinout, labelled by the package names above it or in the caption.
2. **Rows.** Each line with a number in a number column is a row; its name is
   the name-column text between it and its neighbours (wrapped names joined,
   footnote marks dropped). Pages with the same caption and column label make
   one pinout (tables continued over pages).
3. **Names.** Compared upper case, without `~{}`, `/`, `#`, `!` and footnote
   marks, as sets of alternatives split on `/`, `( )`, `,` and "or" (`DO (IO1)`
   matches `IO1`), with aliases GND=VSS, VCC=VDD, NC=N/C=DNU, EP=PAD=EPAD.
4. **Download.** Over stdio any URL; over HTTP/SSE only hosts that resolve to
   public addresses, every redirect checked. At most 50 MB, must start
   `%PDF`. Cached by URL in the user cache folder; parsed tables cached by
   file hash.
5. **Roots.** A local `datasheet` path is checked against `--root`.
