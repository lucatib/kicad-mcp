# schematic_audit and move_symbols — tidy a drawn schematic

**Date:** 2026-12-11
**Status:** Draft, awaiting approval

## 1. Purpose

A hand-drawn sheet can follow the signal well and still have ugly spots:
long wires that detour, wires of different nets crossing, a part joined by a
label to a net drawn a few millimetres away, a part sitting far from what it
connects to. The first case is amplikt88's driver: V2B's anode wire (LTP_A1)
runs down past LTP_K to C8, D7 hangs on an LTP_K label beside the cathode bus,
R10 reaches V2B's grid by an LTP_G1 label.

The user wants those spots fixed **without re-laying out the sheet**: its
overall arrangement is theirs and stays. Readability means few, short wires
and few crossings.

Three tools, used together by the agent and the user:

- `schematic_audit` finds and measures the ugly spots.
- `move_symbols` moves, rotates or mirrors parts and redraws only the wiring
  the move breaks.
- `redraw_nets` redraws the wiring of named nets whose parts are fine but
  whose drawn path is not (amplikt88's LTP_A1 is such a wire: nothing needs
  to move, the route does).

The agent decides the moves with the user, following schematic conventions
(signal left to right, anodes/collectors up, supply rails at the top, ground
at the bottom), and shows before/after pictures. An automatic optimiser is a
possible later step built on these two (the audit's numbers as its score,
`move_symbols` as its move); it is not part of this work.

## 2. Goals, non-goals, anti-goals

Goals
- Report crossings, long or detouring wires, label joins that could be
  wires, and parts far from their connections, with coordinates and a
  picture, on one sheet.
- Move parts (alone or as a group) and keep every connection, drawn as wires
  where possible.
- Prove every write: identical kicad-cli netlist, ERC no worse.

Non-goals
- Re-laying out a whole sheet; choosing moves automatically.
- Changing the circuit. Removing a crossing that comes from the circuit's
  topology (amplikt88: the left anode drives the lower KT88) is a design
  change, outside these tools.
- PCB changes. The netlist stays identical, so the board is unaffected.

Anti-goals (a failure even if it "works")
- Any change of connectivity, however small.
- Rerouting wiring the move did not touch: the user's drawing elsewhere must
  stay byte-for-byte the same.
- Leaving a moved part connected by a new label when a clear wire path
  exists, or silently dropping a power symbol.

## 3. Constraints

- File-based: KiCad 10 has no schematic IPC API. Writing to a sheet open in
  Eeschema is refused the same way `route_nets` refuses (file changed on
  disk while working); the user closes or saves the sheet first.
- Reuse `route_nets`' machinery: grid router, `route_islands` (joins loose
  pins to existing drawn wiring with junctions), and `route_and_verify`'s
  check (netlist identical, ERC count not higher; otherwise nothing written).
- One sheet per call; hierarchical sheets are each their own file.
- The 1.27 mm connection grid: moves are snapped to it.

## 4. Approaches considered

- **A. Audit + guided moves (chosen).** Two primitive tools; the agent and
  user decide the moves. Controllable, keeps the user's style, small to
  build and test; its pieces are what B would need anyway.
- **B. Automatic local optimiser** (`tidy_schematic(region)`): tries moves
  and mirrors, scores crossings and length, applies the best. Rejected for
  now: a generic score does not know schematic conventions and can produce
  "optimal" but odd layouts; harder to build and test.
- **C. Whole-sheet layout engine** (ELK layered, as netlistsvg uses).
  Rejected: the user wants to keep their arrangement.

## 5. schematic_audit

`schematic_audit(path, region=None, max_items=50, picture=True)`

`region` is an optional box `[x1, y1, x2, y2]` in mm; findings outside it are
left out (totals still cover the whole sheet). Read-only.

Returns:

- **totals**: crossings, total wire length (mm), local labels, label-joined
  nets; the score `move_symbols` reports before/after.
- **crossings**: each point where wires of two different nets cross with no
  connection (interior to both, no junction); the two net names, the point.
- **long_wires**: per net, drawn wire length against the Manhattan length of
  the smallest tree spanning its connection points ("detour"); nets with
  detour above 1.5 or a single run over 50 mm, worst first, with the runs.
- **label_joins**: nets (or parts of nets) joined by local labels whose
  connection points are within 40 mm of the rest of the net: candidates for
  `route_nets`, including partly drawn nets.
- **far_parts**: parts whose pins are far from the other pins on their nets
  (distance from each pin to the nearest connection point of the same net,
  summed per part), worst first.
- **picture** (when asked): a PNG of the region (or the sheet), plotted with
  kicad-cli, with the crossings and the worst long wires marked.

Thresholds (1.5, 50 mm, 40 mm) are defaults the builder may expose as
arguments.

Connectivity for the audit follows KiCad's rules as `route_nets` does: a
wire end, pin, label or junction on a wire joins it; a plain crossing does
not. Net names come from kicad-cli's netlist.

## 6. move_symbols

`move_symbols(path, moves, dry_run=False, picture=True, project_dir=None)`

`moves` is a list of `{reference, unit?, to: [x, y] | by: [dx, dy],
angle?, mirror?: "x" | "y" | null}`. All moves in one call form one group and
are applied and verified together (so two units can swap places).

Steps:

1. **Classify the wiring around the group.**
   - *Carried along*: wires, junctions, labels, power symbols, no-connect
     flags and PWR_FLAGs that connect only to pins of moved parts (e.g. a GND
     symbol on a resistor's foot, the wire between two moved parts). They are
     transformed with the group.
   - *Broken*: wire runs from a moved pin to anything that stays. Each is
     removed back to the first point where something else connects (as
     `disconnect_pins` does), leaving the rest of the net's drawing intact.
2. **Transform** the symbols (position, angle, mirror) and their fields
   (fields keep their offset from the symbol, rotated/mirrored with it so
   they stay readable; the builder may reuse KiCad's autoplace convention).
3. **Check the landing**: no moved pin may land on a wire, pin or label of
   another net, nor body overlap another part (`placement_warnings`). If it
   does, refuse and report where.
4. **Reconnect** each broken connection.
   - *Signal nets*: with `route_islands`, the moved pin as a loose pin and,
     as its only island, the piece of drawing its run was cut from (recorded
     at the cut point). Other islands of the same net are not joined: a move
     must not add wiring between parts that were not moved. Junctions where
     new wires meet old ones. If no clear path exists, fall back to a local
     label with the net's name and report it.
   - *Power nets* (GND, B+ and the like): a new power symbol of the same kind
     on the moved pin, oriented away from the part, instead of a wire back to
     the shared rail. This follows the KiCad convention and keeps wires few.
     *(Design call, not the user's: change it if a rail should stay drawn.)*
5. **Verify** as `route_and_verify` does: identical netlist, ERC count not
   higher, file unchanged on disk meanwhile; otherwise nothing is written.

Returns what moved, wires carried/removed/added, fallbacks, the audit totals
before and after (crossings, wire length, labels), and a before/after PNG
pair when `picture` is true. `dry_run` does everything but write.

## 7. redraw_nets

`redraw_nets(path, nets, dry_run=False, picture=True, project_dir=None)`

For each named signal net: remove its drawn wires and junctions and its
local labels but one (the kept label is put back on the new wiring as
`route_nets` does), then route it afresh as one tree with the grid router.
Pins, power symbols, global and hierarchical labels stay where they are.
Power nets are refused (they are drawn with symbols, not redrawn). Verified
like the others; returns the audit totals before and after, and pictures.

This is `route_nets` applied to a net that is already drawn; the user's
other nets stay untouched.

## 8. Testing

On the same small generated sheets as `test_wiring.py`, plus a fixture copy
of the amplikt88 driver area:

- audit counts a known crossing, a known detour, a label join, a far part;
- moving a part with a carried GND symbol keeps the symbol and the netlist;
- moving a part wired into a drawn bus re-joins it with a junction;
- swapping two units' positions in one call verifies as one change;
- a move landing a pin on another net's wire is refused, file untouched;
- the user's drawing outside the broken runs is unchanged byte for byte;
- moving a part cut from a shared GND wire gets its own GND symbol;
- `redraw_nets` shortens a detouring net and leaves other nets unchanged.

Run only the new test files and `test_wiring.py`/`test_router.py` during
work; the full suite once at the end.

## 9. Left to the builder

- Picture rendering (kicad-cli SVG/PDF plot rasterised with what
  `pcb_view.py` already uses) and how marks are drawn.
- Exact field placement after rotate/mirror.
- Whether the audit's thresholds are arguments.
- Shared code layout (a `tidy.py` module beside `wiring.py` is the obvious
  place).
