# kicad-mcp

An MCP server for **KiCad 10** on Windows, Linux and macOS. It gives an LLM live
access to the board open in KiCad, file-based access to schematics and boards,
library search, schematic and board editing, autorouting, Altium import, and a
Python escape hatch for everything else.

Verified with KiCad 10.0.6, 10.0.7 and 10.0.8 (`kicad-python` 0.7.1/0.8.0, `mcp` 2.x).

Each tool's full behaviour is in its description, which the client reads. This
file covers installing it and what is worth knowing up front.

## Install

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

On Linux and macOS use `.venv/bin/python`. `doctor` checks every dependency,
the IPC server and the KiCad install it found, with a remedy for each failure.
For KiCad somewhere else (portable copy, other drive, several versions), set
`KICAD_MCP_KICAD_ROOT` to the folder that contains `bin`. Flatpak and AppImage
builds are not supported.

To update, run `git pull`. Run `pip install -e .` again when dependencies
change, then reconnect the server.

## Client configuration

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

## Tools

| Area | Tools |
|---|---|
| Environment | `kicad_status` (install, live connection, Freerouting version, stale code), `install_freerouting` |
| Board, read (live, or a `.kicad_pcb` via `path`) | `get_board_summary`, `list_footprints`, `get_footprint`, `list_nets`, `get_layers`, `get_stackup`, `list_tracks_vias`, `list_zones`, `list_board_shapes`, `get_selection` (live only) |
| Board, checks | `validate_board_outline`, `run_drc`, `render_pcb_3d` |
| Board, edit | `update_board_from_schematic`, `place_footprints`, `add_board_footprint`, `set_board_outline`, `extend_board`, `set_net_classes` |
| Routing | `route_board` (built-in grid router or Freerouting), `unroute_board` |
| Schematic, read | `open_schematic`, `list_schematic_symbols`, `schematic_netlist`, `find_parts`, `circuit_around`, `find_project_files`, `run_erc`, `export_bom`, `export_schematic`, `list_variants` |
| Schematic, edit | `add_symbol_to_schematic`, `label_pins`, `set_symbol_fields`, `mark_pins_unused`, `rewire_power_symbol`, `move_symbol_fields`, `add_decoupling_capacitors`, `remove_symbols`, `disconnect_pins`, `rename_labels`, `edit_notes`, `route_nets` |
| Generation | `create_pinout_schematic` (MCU sheet from a firmware pin map) |
| Libraries | `list_symbol_libraries`, `search_symbols`, `get_symbol_pins`, `create_library_symbol`, `search_footprints`, `get_library_footprint`, `create_library_footprint` |
| Import | `import_altium` (`.SchDoc`/`.PcbDoc`/`.PrjPcb` to a linked KiCad project, variants included) |
| Escape hatch | `run_kicad_script` |

For live PCB inspection and placement only, set `KICAD_MCP_LIVE_BOARD` in the
server's MCP `env` to the absolute path of an existing `.kicad_pcb` and
restart the server. The tools check KiCad's reported board path on each call.
Use a dedicated PCB editor and keep the configured board open throughout the
session. KiCad 10 validates subsequent IPC requests by filename.

The scoped tools provide board summary, footprint and net listing, and live
placement without a file-edit fallback. Use an operating system sandbox when
the server process needs filesystem or network isolation.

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
jobs. It does not shove tracks aside.

`router="freerouting"` exports the board to Specctra DSN, runs
[Freerouting](https://github.com/freerouting/freerouting) and imports the result.
It completes dense boards, but it follows only the net classes, not the
`.kicad_dru` rules. After either router, run `run_drc`.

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
  macOS, `notify-send` on Linux). Dry runs are silent. Set
  `KICAD_MCP_NOTIFY=0` to switch alerts off.
- **Open the PCB editor from the project manager.** KiCad's API serves only open
  editors, and a standalone `pcbnew` is a different process.
- **Schematics are file-based.** KiCad 10 has no schematic API. If a schematic
  is open while a tool edits it, use File > Revert in KiCad, and don't save
  first. Save your own edits before asking for a file-based change.
- **Hierarchy.** Symbols are annotated per sheet use, and references are unique
  across the project. A local label stays on its sheet; rails become power
  symbols, and global nets become global labels.
- **Libraries** resolve as in KiCad: global and project tables, nested tables
  and `${...}` path variables.
- **Stale server.** After a `git pull`, a running server still has the old code.
  `kicad_status` reports `server.code: stale`. Reconnect the server or restart
  the client.
- **`run_kicad_script` runs arbitrary Python with your privileges.** It is there
  for full API access. Use it only with files you trust.

## Tests

```powershell
.venv\Scripts\python.exe -m pytest -q
```

The suite runs in parallel (`-n0` for a single process). `requires_kicad`
tests need an install. `slow` tests are skipped by default: `-m slow` runs only
them, `-m ""` runs everything. Live IPC behaviour is checked by hand.

## License

MIT
