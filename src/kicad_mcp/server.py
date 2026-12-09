"""MCP server exposing KiCad 10.

Tool design principle: a curated surface for the things people actually do,
plus `run_kicad_script` for everything else. Wrapping every API method one-to-one
would produce hundreds of tools and measurably worse tool selection; the escape
hatch gives full coverage without that cost.

Errors are returned as data, never raised as protocol errors. A model can act on
{"error": ..., "remedy": "open the PCB editor"}; it cannot act on a traceback.
"""

from __future__ import annotations

import faulthandler
import fnmatch
import functools
import inspect
import os
import sys
import traceback
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from . import freshness  # first: its snapshot of src/ is the code this process loads
from . import cli as kcli
from .altium import importer as _altium_importer
from . import board_edit, circuit, freerouting, hierarchy, notify, pcb_common, pcb_file, pcb_live, selection, units
from .discovery import find_install, find_installs
from .editor import SchematicEditor, add_decoupling_capacitors as _add_decoupling_capacitors
from .errors import KicadMcpError, NoEditorOpenError, ToolInputError
from .footprints import FootprintIndex, footprint_warning
from .generator import generate_pinout_schematic
from .library import create_symbol
from .schematic import Schematic, find_project_schematics
from .session import SESSION, translate
from .symbols import SymbolIndex
from . import wiring

mcp = MCPServer(
    name="kicad",
    version="0.2.0",
    instructions=(
        "Tools for KiCad 10. Live PCB access needs KiCad running with the PCB "
        "editor open; schematic tools work on files and need neither. "
        "Call kicad_status first if anything is unexpected. "
        "All PCB dimensions are millimetres. "
        "A board edit written to the file while KiCad has the board open returns "
        "kicad_reload: pass its message on to the user. "
        "Read designs through these tools, not through exported PDFs or images: "
        "the tools give exact nets, pins and values. For questions about parts and "
        "nets ('what is around the shunt', 'which parts set the buck's output') use "
        "find_parts to locate parts by description, value or value range, and "
        "circuit_around to see what is wired to a part or net; schematic_netlist "
        "is the whole design at once. "
        "route_board autoroutes with a built-in grid router or, with "
        "router='freerouting', with Freerouting (better on dense boards); "
        "kicad_status says whether Freerouting is installed and up to date, "
        "and install_freerouting installs the latest release."
    ),
)

_INSTALL = None
_INDEX_CACHE: dict[str, SymbolIndex] = {}
_FP_INDEX_CACHE: dict[str, FootprintIndex] = {}


def install():
    global _INSTALL
    if _INSTALL is None:
        _INSTALL = find_install()
    return _INSTALL


def symbol_index(project_dir: str | None = None) -> SymbolIndex:
    key = str(project_dir or "")
    if key not in _INDEX_CACHE:
        _INDEX_CACHE[key] = SymbolIndex(install(), Path(project_dir) if project_dir else None)
    return _INDEX_CACHE[key]


def footprint_index(project_dir: str | None = None) -> FootprintIndex:
    key = str(project_dir or "")
    if key not in _FP_INDEX_CACHE:
        _FP_INDEX_CACHE[key] = FootprintIndex(install(), Path(project_dir) if project_dir else None)
    return _FP_INDEX_CACHE[key]


def _project_dir_of(path: str, project_dir: str | None) -> str:
    """The project a file belongs to, where its sym-lib-table and fp-lib-table live.

    The folder of the .kicad_pro beside it or a few folders above; a file in
    no project is its own, in its own folder.
    """
    if project_dir:
        return project_dir
    return str(hierarchy.find_project_dir(path) or Path(path).resolve().parent)


def tool_result(fn):
    """Convert exceptions into structured, actionable tool output.

    An error from a server whose source changed on disk after it started also
    says so: the error may be one the code on disk already fixes.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs) -> dict:
        try:
            return fn(*args, **kwargs)
        except KicadMcpError as exc:
            return _with_stale_hint(exc.as_dict())
        except Exception as exc:  # noqa: BLE001 - boundary: nothing may escape
            translated = translate(exc)
            if isinstance(translated, KicadMcpError):
                return _with_stale_hint(translated.as_dict())
            return _with_stale_hint({
                "error": type(exc).__name__,
                "message": str(exc),
                "traceback": traceback.format_exc()[-2000:],
            })

    return wrapper


def _with_stale_hint(out: dict) -> dict:
    try:
        stale = freshness.report()
    except Exception:  # noqa: BLE001 - a hint must never hide the real error
        stale = None
    if stale:
        out["stale_server"] = stale
    return out


def _cap(items: list, limit: int) -> dict:
    """Cap a result list and say so, rather than silently truncating.

    Boards routinely hold thousands of items; an uncapped dump would exhaust the
    context window and the model would never know it saw a partial view.
    """
    total = len(items)
    shown = items[:limit]
    out: dict[str, Any] = {"count": total, "shown": len(shown), "items": shown}
    if total > len(shown):
        out["truncated"] = True
        out["hint"] = f"{total - len(shown)} more; narrow the filter or raise limit."
    return out


def _match(text: str, pattern: str | None) -> bool:
    if not pattern:
        return True
    return fnmatch.fnmatch(str(text).lower(), pattern.lower())


def _filter_footprints(rows: list[dict], reference: str | None, value: str | None, limit: int) -> dict:
    items = [row for row in rows if _match(row["reference"], reference) and _match(row["value"], value)]
    items.sort(key=lambda row: row["reference"])
    return _cap(items, limit)


def _filter_nets(rows: list[dict], name: str | None, limit: int) -> dict:
    items = [row for row in rows if _match(row["name"], name)]
    items.sort(key=lambda row: row["name"])
    return _cap(items, limit)


# --- environment ---------------------------------------------------------


@mcp.tool()
@tool_result
def kicad_status() -> dict:
    """Report the KiCad environment: install, versions, live connection, which capabilities are available, and whether this server still runs the code on disk (`server.code`). Call this first when anything behaves unexpectedly."""
    out: dict[str, Any] = {}
    try:
        inst = install()
        out["install"] = inst.to_dict()
        out["all_installs"] = [i.to_dict() for i in find_installs()]
    except KicadMcpError as exc:
        out["install_error"] = exc.as_dict()
        return out

    out["live"] = SESSION.status()
    try:
        import pcbnew  # noqa: PLC0415

        out["pcbnew"] = {"available": True, "build": pcbnew.GetBuildVersion()}
    except Exception as exc:  # noqa: BLE001
        out["pcbnew"] = {"available": False, "reason": str(exc)}

    out["freerouting"] = freerouting.status()
    out["capabilities"] = {
        "live_pcb": out["live"].get("board_open", False),
        "headless_pcb": out["pcbnew"]["available"],
        "schematic_files": True,
        "schematic_ipc": False,
        "freerouting": out["freerouting"]["installed"] is not None,
    }
    out["notes"] = [
        "KiCad 10 has no schematic IPC API; schematic tools are file-based.",
        "Live PCB tools need the PCB editor open, not just KiCad running.",
    ]
    out["server"] = freshness.status()
    if out["server"]["code"] == "stale":
        out["notes"].insert(0, "This server runs code older than its source on disk: "
                               + freshness.RESTART_REMEDY)
    return out


# --- PCB -----------------------------------------------------------------
#
# Every read tool takes an optional `path`. Without it the tool asks the board
# open in KiCad (live, unsaved edits included); with it the tool reads that
# .kicad_pcb through pcbnew, so it works with KiCad closed.

_PATH_DOC = (
    " Pass `path` (a .kicad_pcb) to read the saved file instead of the live "
    "board; that works with KiCad closed."
)


def _with_path_doc(fn):
    fn.__doc__ = (fn.__doc__ or "") + _PATH_DOC
    return fn


@mcp.tool()
@tool_result
@_with_path_doc
def get_board_summary(path: str | None = None) -> dict:
    """Summarise a board: name, layer count, item counts, title block, and origin. A cheap orientation call before more specific queries."""
    if path:
        return pcb_file.summary(path)
    return pcb_live.summary(SESSION.board())


@mcp.tool()
@tool_result
@_with_path_doc
def list_footprints(reference: str | None = None, value: str | None = None,
                    limit: int = 200, path: str | None = None) -> dict:
    """List footprints on a board. Filter with glob patterns on reference (e.g. 'R*') or value (e.g. '10k'). Positions are millimetres."""
    rows = pcb_file.footprints(path) if path else pcb_live.footprints(SESSION.board())
    return _filter_footprints(rows, reference, value, limit)


@mcp.tool()
@tool_result
@_with_path_doc
def get_footprint(reference: str, include_shapes: bool = False,
                  path: str | None = None) -> dict:
    """Full detail for one footprint: every pad with its net, position, type (SMD, PTH, NPTH), copper shape and size, and drill (circle or oblong slot, in mm), plus its 3D models with offset, rotation and scale. Set `include_shapes` to add the footprint's graphics -- silkscreen, courtyard, fab, Edge.Cuts slots -- grouped by layer."""
    if path:
        found = pcb_file.footprint(path, reference, include_shapes)
    else:
        found = pcb_live.footprint(SESSION.board(), reference, include_shapes)
    if found is not None:
        return found
    return {
        "error": "NotFound",
        "message": f"No footprint with reference {reference!r} on the board.",
        "remedy": "Call list_footprints to see available references.",
    }


@mcp.tool()
@tool_result
@_with_path_doc
def list_nets(name: str | None = None, limit: int = 300, path: str | None = None) -> dict:
    """List nets on a board, optionally filtered by a glob pattern on the net name."""
    rows = pcb_file.nets(path) if path else pcb_live.nets(SESSION.board())
    return _filter_nets(rows, name, limit)


@mcp.tool()
@tool_result
@_with_path_doc
def get_layers(path: str | None = None) -> dict:
    """List the board's enabled, visible, and active layers with their names."""
    if path:
        return pcb_file.layers(path)
    return pcb_live.layers(SESSION.board())


@mcp.tool()
@tool_result
@_with_path_doc
def get_stackup(path: str | None = None) -> dict:
    """The board's physical stackup: layer order, materials, and thicknesses."""
    if path:
        return pcb_file.stackup(path)
    return pcb_live.stackup(SESSION.board())


@mcp.tool()
@tool_result
@_with_path_doc
def list_board_shapes(layer: str | None = None, shape_type: str | None = None,
                      include_footprints: bool = False, limit: int = 300,
                      path: str | None = None) -> dict:
    """List graphic shapes on a board: lines, arcs, circles, rectangles, polygons and beziers, with uuid, layer, stroke width and geometry in millimetres.

    Filter by `layer` (glob; short names like 'F.SilkS' work) and `shape_type`
    ('segment', 'arc', 'circle', 'rectangle', 'polygon', 'bezier'). Board
    outline and cutouts are layer 'Edge.Cuts'. Set `include_footprints` to also
    list footprint graphics -- slots, cutouts, courtyards -- each tagged with
    its footprint's reference.
    """
    if path:
        rows = pcb_file.shapes(path, include_footprints, layer)
    else:
        rows = pcb_live.shapes(SESSION.board(), include_footprints, layer)
    return _cap(pcb_common.filter_shape_type(rows, shape_type), limit)


@mcp.tool()
@tool_result
def validate_board_outline(path: str) -> dict:
    """Check that a board's Edge.Cuts forms closed outlines, the way KiCad's 3D viewer, exports and DRC build them.

    Reports validity, each outline's bounding box and area (mm, mm^2) with its
    cutouts -- including slots drawn on Edge.Cuts inside footprints -- and any
    Edge.Cuts ends that meet nothing. An invalid outline makes KiCad fall back
    to the bounding box and drop every cutout. Reads the saved .kicad_pcb, so
    save the board first.
    """
    return pcb_file.outline(path)


@mcp.tool()
@tool_result
def get_selection() -> dict:
    """What the user currently has selected in KiCad, enriched with footprint reference/value/library/layer when selection positions match the live board. The raw selected object data remains in each row."""
    board = SESSION.board()
    selected = []
    for item in board.get_selection():
        entry: dict[str, Any] = {"type": type(item).__name__}
        for attr in ("reference", "name", "number"):
            if hasattr(item, attr):
                entry[attr] = str(getattr(item, attr))
        if hasattr(item, "position"):
            entry["position"] = units.point_to_mm(item.position)
        item_id = getattr(item, "id", None)
        if item_id is not None:
            entry["uuid"] = str(getattr(item_id, "value", item_id))
        selected.append(entry)

    footprints = []
    for fp, row in zip(board.get_footprints(), pcb_live.footprints(board)):
        row["uuid"] = str(getattr(getattr(fp, "id", None), "value", ""))
        footprints.append(row)

    result = selection.enrich(selected, footprints)
    shown = _cap(result.pop("items"), 200)
    result.update(shown)
    result["selected"] = len(selected)
    result["selection_empty"] = not selected
    return result


@mcp.tool()
@tool_result
@_with_path_doc
def list_tracks_vias(net: str | None = None, limit: int = 300,
                     path: str | None = None) -> dict:
    """List tracks and vias on a board, optionally filtered by net name."""
    rows = pcb_file.tracks_vias(path) if path else pcb_live.tracks_vias(SESSION.board())
    return _cap([r for r in rows if not net or _match(r["net"], net)], limit)


@mcp.tool()
@tool_result
@_with_path_doc
def list_zones(limit: int = 100, path: str | None = None) -> dict:
    """List copper zones on a board with their nets and layers."""
    rows = pcb_file.zones(path) if path else pcb_live.zones(SESSION.board())
    return _cap(rows, limit)


# --- schematic (file-based) ---------------------------------------------


@mcp.tool()
@tool_result
def open_schematic(path: str) -> dict:
    """Open a .kicad_sch file and summarise it: title block, counts, child sheets, and the text of its notes. Works with KiCad closed - schematic access is file-based because KiCad 10 has no schematic IPC API."""
    return Schematic.load(path).summary()


@mcp.tool()
@tool_result
def list_schematic_symbols(path: str, reference: str | None = None,
                           value: str | None = None, sheet: str | None = None,
                           hierarchy: bool = True, include_power: bool = False,
                           limit: int = 300, offset: int = 0) -> dict:
    """List symbols placed in a schematic and, by default, in every sheet below it.

    Each has reference, value, lib_id, position, footprint, its sheet (name
    path such as "/Motori 24V/") and file. A sheet used twice lists its
    symbols once per use, with that use's reference. `hierarchy` False lists
    only `path` itself. Power symbols (#PWR, #FLG) are left out unless
    `include_power`. `reference`, `value` and `sheet` are globs. Page with
    `offset`/`limit`. For a search by description or value range use find_parts.
    """
    from .schematic import hierarchy_symbols  # noqa: PLC0415
    if hierarchy:
        found = hierarchy_symbols(path)
    else:
        sch = Schematic.load(path)
        found = [(sym, "/", str(sch.path)) for sym in sch.symbols()]
    items = []
    for sym, sheet_names, file in found:
        if not include_power and sym.reference.startswith("#"):
            continue
        if not (_match(sym.reference, reference) and _match(sym.value, value) and _match(sheet_names, sheet)):
            continue
        items.append({**sym.to_dict(), "sheet": sheet_names, "file": file})
    items.sort(key=lambda d: circuit.natural_key(d["reference"]))
    out = _cap(items[offset:], limit)
    out["count"] = len(items)
    if offset:
        out["offset"] = offset
    if out.get("truncated"):
        out["hint"] = f"{len(items) - offset - out['shown']} more: pass offset={offset + out['shown']}, or narrow the filter."
    return out


@mcp.tool()
@tool_result
def find_project_files(directory: str) -> dict:
    """List KiCad project files in a directory: schematics, boards, and project files."""
    d = Path(directory)
    return {
        "directory": str(d),
        "schematics": find_project_schematics(d),
        "boards": sorted(str(p) for p in d.glob("*.kicad_pcb")),
        "projects": sorted(str(p) for p in d.glob("*.kicad_pro")),
    }


@mcp.tool()
@tool_result
def schematic_netlist(path: str, include_nodes: bool = True, reference: str | None = None,
                      net: str | None = None, include_unconnected: bool = False,
                      limit: int = 400, offset: int = 0, variant: str | None = None) -> dict:
    """A schematic's netlist via kicad-cli, whole hierarchy: components and nets with their pins.

    `reference` (glob) keeps those components and the nets they touch; `net`
    (glob on the full name or its last part) keeps those nets and their
    components. Single-pin "unconnected-(...)" nets are left out unless
    `include_unconnected`. Components and nets are each paged with
    `offset`/`limit`; `truncated` says when more remain. `variant` (see
    list_variants) netlists that design variant. For one part's neighbourhood
    use circuit_around, for a search find_parts.
    """
    import fnmatch  # noqa: PLC0415
    import tempfile  # noqa: PLC0415
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-netlist-") as tmp:
        result = kcli.export_netlist(install(), path, output=Path(tmp) / "netlist.xml", variant=variant)
        if not result.get("output_file"):
            return {"error": "NetlistFailed", "message": result.get("stderr") or result.get("stdout"),
                    "remedy": "Check the schematic path and that the file is valid."}
        parsed = kcli.parse_kicadxml_netlist(result["output_file"])
    nets = parsed["nets"]
    comps = parsed["components"]
    if not include_unconnected:
        nets = [n for n in nets if not n["name"].startswith("unconnected-")]

    def net_ok(name: str) -> bool:
        return fnmatch.fnmatchcase(name, net) or fnmatch.fnmatchcase(name.rsplit("/", 1)[-1], net)

    if reference:
        refs = {c["reference"] for c in comps if fnmatch.fnmatchcase(c["reference"], reference)}
        nets = [n for n in nets if any(nd["reference"] in refs for nd in n["nodes"])]
        comps = [c for c in comps if c["reference"] in refs]
    if net:
        nets = [n for n in nets if net_ok(n["name"])]
        refs = {nd["reference"] for n in nets for nd in n["nodes"]}
        comps = [c for c in comps if c["reference"] in refs]
    if not include_nodes:
        nets = [{k: v for k, v in n.items() if k != "nodes"} for n in nets]
    out = {
        "source": str(Path(path).resolve()),
        "component_count": len(comps),
        "net_count": len(nets),
        "components": comps[offset:offset + limit],
        "nets": nets[offset:offset + limit],
    }
    more = max(len(comps), len(nets)) - (offset + limit)
    if more > 0:
        out["truncated"] = True
        out["hint"] = (f"Showing {offset}..{offset + limit}; pass offset={offset + limit} for the next page, "
                       "or filter with reference/net.")
    if offset:
        out["offset"] = offset
    return out


@mcp.tool()
@tool_result
def find_parts(path: str, query: str | None = None, reference: str | None = None,
               sheet: str | None = None, min_value: float | None = None,
               max_value: float | None = None, net: str | None = None,
               limit: int = 50, variant: str | None = None) -> dict:
    """Find parts anywhere in a design's hierarchy, and the net on each of their pins.

    `path` is the root .kicad_sch. `query` holds terms, each matched as a
    substring (or a glob with *) against reference, value, footprint, lib_id,
    description, keywords, sheet name and every field; parts matching more
    terms come first ("current sense amplifier", "INA*", "0R01").
    `min_value`/`max_value` keep parts whose value parses as a number in base
    units ("4K99" 4990, "0R01" 0.01, "100n" 1e-7): reference="R*",
    max_value=0.1, min_value=0.0001 finds low-ohm shunts and skips 0R links.
    `reference` and `sheet` are globs, `net` keeps parts with a pin on that net.
    Then call circuit_around on a part to see what it is wired to.
    """
    c = circuit.load(install(), path, variant=variant)
    return circuit.find_parts(c, query=query, reference=reference, sheet=sheet, min_value=min_value,
                              max_value=max_value, net=net, limit=limit)


@mcp.tool()
@tool_result
def circuit_around(path: str, reference: str | None = None, net: str | None = None,
                   hops: int = 1, max_fanout: int = 12, include_power: bool = False,
                   limit: int = 120, variant: str | None = None) -> dict:
    """What is wired to a part or a net: the parts, their pins and the nets between them, `hops` out.

    `path` is the root .kicad_sch; give `reference` (e.g. "R12") or `net` (full
    hierarchical name, or the last part of it when unique). Hop 1 is the
    parts on the part's nets (or on the net); each further hop follows the
    nets of the parts just found. Supply and ground nets, and nets with more
    than `max_fanout` pins, are not followed but listed in `boundary`, so a
    shunt's answer is its sense amplifier and filter, not half the board.
    `include_power` follows supplies too. The part asked about lists every
    pin, unconnected ones included; the others list the pins on the nets shown.
    Each net lists its pins as "U5.3 (IN+) INA181".
    """
    c = circuit.load(install(), path, variant=variant)
    return circuit.circuit_around(c, reference=reference, net=net, hops=hops, max_fanout=max_fanout,
                                  include_power=include_power, limit=limit)


@mcp.tool()
@tool_result
def run_erc(path: str, severity_all: bool = False) -> dict:
    """Run Electrical Rules Check on a schematic via kicad-cli and return the report. A non-zero violation count is a result, not a failure."""
    return kcli.run_erc(install(), path, severity_all=severity_all)


@mcp.tool()
@tool_result
def run_drc(path: str, violation_type: str | None = None, severity: str | None = None,
            limit: int = 100) -> dict:
    """Run Design Rules Check on a .kicad_pcb file via kicad-cli.

    Returns counts over the whole report -- by type (e.g. invalid_outline,
    clearance) and by severity -- plus unconnected and schematic-parity counts,
    and a list of violations capped at `limit`. Narrow the list with
    `violation_type` (glob, e.g. 'invalid_outline' or 'silk_*') and `severity`
    ('error' or 'warning'). The full JSON stays in `report_file`.
    """
    return kcli.pcb_drc(install(), path, violation_type=violation_type,
                        severity=severity, limit=limit)


@mcp.tool()
@tool_result
def render_pcb_3d(path: str, output: str | None = None, side: str = "top",
                  width: int = 1600, height: int = 1200, quality: str = "basic",
                  rotate: str | None = None, zoom: float = 1.0,
                  perspective: bool = False, inline: bool = True,
                  variant: str | None = None) -> dict | list[dict | Image]:
    """Render a .kicad_pcb in 3D via kicad-cli, as KiCad's 3D viewer shows it -- board outline, cutouts, milled slots, holes, components and 3D models. Works with KiCad closed.

    `side`: top, bottom, left, right, front or back. `rotate` takes 'X,Y,Z'
    degrees ('-45,0,45' is isometric). `quality`: basic, high, user or
    job_settings. `output` is a .png/.jpg path; by default the image goes to
    the temp folder. Returns the file path, and with `inline` (default) the
    image itself to look at. `variant` (see list_variants) renders that design
    variant, without the parts it does not fit.
    """
    result = kcli.render_pcb(install(), path, output=output, side=side, width=width,
                             height=height, quality=quality, rotate=rotate, zoom=zoom,
                             perspective=perspective, variant=variant)
    if inline and result.get("output_file"):
        return [result, Image(path=result["output_file"])]
    return result


@mcp.tool()
@tool_result
def export_bom(path: str, output: str | None = None, variant: str | None = None) -> dict:
    """Export a Bill of Materials from a schematic to CSV via kicad-cli.

    `variant` exports the BOM of one design variant (its not-fitted parts are
    marked DNP); call list_variants first for the names. Without it, the
    default variant, i.e. the design as drawn.
    """
    return kcli.export_bom(install(), path, output, variant=variant)


@mcp.tool()
@tool_result
def list_variants(path: str) -> dict:
    """List a project's design variants and what each one changes. Works with KiCad closed.

    `path` is any file of the project (.kicad_sch, .kicad_pcb or .kicad_pro).
    For each variant: its description, the parts it does not fit, the parts it
    leaves out of the BOM or the board, and the fields it gives other values.
    Pass a name as `variant` to export_bom, export_schematic,
    schematic_netlist or render_pcb_3d.
    """
    out = kcli.variant_summary(path)
    if not out["variants"]:
        out["note"] = ("This project has no variants: every export is the design as drawn. "
                       "Variants are defined in KiCad's schematic editor (KiCad 10 or later).")
    return out


@mcp.tool()
@tool_result
def export_schematic(path: str, fmt: str = "pdf", output: str | None = None,
                     variant: str | None = None) -> dict:
    """Plot a schematic to pdf, svg, dxf, ps, or hpgl via kicad-cli. `variant` (see list_variants) plots that design variant."""
    return kcli.export_plot(install(), path, fmt, output, variant=variant)


# --- import --------------------------------------------------------------


@mcp.tool()
@tool_result
def import_altium(sources: list[str] | str, output_dir: str | None = None,
                  project_name: str | None = None, overwrite: bool = False) -> dict:
    """Convert Altium Designer files into a KiCad project whose schematic and board are already linked. Works with KiCad closed.

    `sources` is a folder or a list of .SchDoc / .PcbDoc files; a .PrjPcb is
    optional (loose sheets and a board are enough). Designators are never
    changed: each footprint is linked to its symbol through Altium's
    UniqueIds, sheet by sheet and channel by channel. Whatever the Altium
    files themselves disagree on (a part moved to another sheet but never
    pushed to the board, a value changed on one side) is listed in
    `source_disagreements`, not fixed. `aligned` is true only when KiCad's
    own schematic-parity check and the pad-by-pad net comparison agree.

    The project goes to `output_dir` (default `<name>_kicad` beside the
    sources), which must be empty unless `overwrite`. The full report is
    `import_report.json` there; the result caps each list at 50 entries.
    """
    # The inputs are checked first: a bad call is refused for what is wrong
    # with it, not for a KiCad install it never got far enough to need.
    inputs = _altium_importer.check_inputs(sources, output_dir=output_dir,
                                           project_name=project_name, overwrite=overwrite)
    return _altium_importer.convert(install(), inputs)


# --- symbol libraries ----------------------------------------------------


@mcp.tool()
@tool_result
def list_symbol_libraries(name: str | None = None, include_paths: bool = False,
                          limit: int = 200, project_dir: str | None = None) -> dict:
    """List the symbol libraries available, resolving KiCad's global and project sym-lib-tables. Filter with a glob pattern on the library name (e.g. '*Wurth*', 'Valve'). Names only unless `include_paths` is set."""
    libs = [lib for lib in symbol_index(project_dir).list_libraries() if _match(lib["name"], name)]
    items = libs if include_paths else [lib["name"] for lib in libs]
    return _cap(items, limit)


@mcp.tool()
@tool_result
def search_symbols(query: str, library: str | None = None, limit: int = 40,
                   project_dir: str | None = None) -> dict:
    """Search symbol libraries by name substring, e.g. 'ESP32-S3' or 'LM358'. Returns lib_ids usable with get_symbol_pins and create_pinout_schematic."""
    hits = symbol_index(project_dir).search(query, limit=limit, library=library)
    return {"query": query, "count": len(hits), "results": hits}


@mcp.tool()
@tool_result
def get_symbol_pins(lib_id: str, project_dir: str | None = None) -> dict:
    """Every pin of a library symbol: number, name, electrical type, and position. Use this to learn a part's pinout before wiring it."""
    pins = symbol_index(project_dir).pins(lib_id)
    return {
        "lib_id": lib_id,
        "pin_count": len(pins),
        "pins": [p.to_dict() for p in pins],
    }


@mcp.tool()
@tool_result
def create_library_symbol(
    project_dir: str,
    library: str,
    name: str,
    pins: list[dict],
    reference: str = "U",
    value: str | None = None,
    footprint: str = "",
    datasheet: str = "",
    description: str = "",
    keywords: str = "",
) -> dict:
    """Draw a new symbol into a project's own symbol library, for a part no library has (a module, a custom header).

    `pins` lists {"number", "name", "type", "side"}: type is a KiCad electrical
    type, passive when left out (input, output, bidirectional, tri_state,
    power_in, power_out, open_collector, open_emitter, no_connect, free,
    unspecified); side is left, right, top or bottom. Each side's pins run in
    list order from the top, or from the left, 2.54 mm apart; with no side
    on any pin the first half go left and the rest right. The body is a
    rectangle sized to clear the pin names. `project_dir` is the project's
    folder or any file in it. `library` is a nickname: one in the project's
    sym-lib-table gets the symbol added; a new one becomes
    <project>/<library>.kicad_sym, registered in the project's sym-lib-table.
    Text already in either file is left as it was. Refused, writing nothing:
    a name the library has, the nickname of a global library (a project one
    would hide it), repeated pin numbers, and a folder in no KiCad project.
    Place it with add_symbol_to_schematic as lib_id "<library>:<name>".
    """
    result = create_symbol(
        install(), project_dir, library, name, pins, reference=reference, value=value,
        footprint=footprint, datasheet=datasheet, description=description, keywords=keywords,
    )
    result["warnings"] = []
    warning = footprint_warning(footprint_index(_project_dir_of(project_dir, None)), footprint)
    if warning:
        result["warnings"].append(warning)
    return result


# --- footprint libraries -------------------------------------------------


@mcp.tool()
@tool_result
def search_footprints(query: str, library: str | None = None, limit: int = 40,
                      project_dir: str | None = None) -> dict:
    """Search footprint libraries by name substring, e.g. 'SOIC-8' or 'HLK-PM'. Resolves KiCad's global and project fp-lib-tables, so project-local .pretty libraries are included. Returns Library:Name ids for a symbol's Footprint field."""
    hits = footprint_index(project_dir).search(query, limit=limit, library=library)
    return {"query": query, "count": len(hits), "results": hits}


@mcp.tool()
@tool_result
def get_library_footprint(lib_id: str, project_dir: str | None = None) -> dict:
    """Description, tags, attributes and pad numbers of a library footprint (not the open board -- that is get_footprint). Compare pads with get_symbol_pins before assigning it to a symbol."""
    return footprint_index(project_dir).info(lib_id)


# --- generation ----------------------------------------------------------


@mcp.tool()
@tool_result
def create_pinout_schematic(
    output: str,
    mcu_lib_id: str,
    assignments: dict[str, str],
    title: str = "",
    reference: str = "U1",
    footprint: str = "",
    connect_power: bool = True,
    global_nets: list[str] | None = None,
    project_dir: str | None = None,
) -> dict:
    """Create a .kicad_sch from a firmware pinout by importing a symbol from a KiCad library.

    `assignments` maps pin names or numbers to net names, e.g. {"IO4": "LED_STATUS", "GPIO_8": "SPI_MOSI"}.
    Matching ignores case, underscores and hyphens, so IO4/GPIO_4/io4 all work.
    Each assigned pin gets a wire and, by net: a power symbol for rails (GND, +3V3,
    any power-library name, or a lib_id like "power:+5V"); a global label for names
    in `global_nets` or already global in the project (these reach other sheets);
    otherwise a local label, which connects only within this sheet. Unassigned
    power pins get power symbols and PWR_FLAG automatically. If `output` is a
    sheet of a KiCad project, symbols are annotated under that project's
    hierarchy. The file is written directly and does not need KiCad running.
    """
    return generate_pinout_schematic(
        symbol_index(_project_dir_of(output, project_dir)), output, mcu_lib_id, assignments,
        title=title, mcu_reference=reference, mcu_footprint=footprint,
        connect_power=connect_power, global_nets=global_nets,
    )


# --- editing existing schematics -----------------------------------------


@mcp.tool()
@tool_result
def add_symbol_to_schematic(
    path: str,
    lib_id: str,
    assignments: dict[str, str],
    reference: str | None = None,
    value: str | None = None,
    footprint: str = "",
    x: float | None = None,
    y: float | None = None,
    global_nets: list[str] | None = None,
    unit: int = 1,
    mirror: str | None = None,
    angle: int = 0,
    library_fields: bool = False,
    project_dir: str | None = None,
) -> dict:
    """Place a symbol into an existing .kicad_sch and wire named pins to nets.

    Unlike create_pinout_schematic this edits a file that already has content
    instead of authoring a new one -- existing symbols, wires and labels are
    left untouched. `assignments` maps pin names or numbers to net names, same
    matching rules as create_pinout_schematic (case/underscore/hyphen-insensitive).
    How each pin joins its net, reported as `via`: a power symbol for rails
    (GND, +3V3, any power-library name, a lib_id like "power:+5V", or a power
    net already in the project); a global label for names in `global_nets` or
    already global in the project -- use these for signals that cross sheets;
    otherwise a local label, which connects only within this sheet.
    Unlike an MCU there is no automatic power-pin wiring: a connector's pins are
    not VDD/GND by convention, so nothing is guessed. Call mark_pins_unused
    separately for pins that should be no-connected rather than left floating.
    On a sheet of a KiCad project the symbol is annotated under the project's
    hierarchy, with a reference free across all sheets (one per use of a
    reused sheet, listed in `instances`).
    Without x/y the symbol goes in the first free spot on the page -- right of
    existing parts, wrapping to a new row, never over the title block; if the
    sheet is full it refuses rather than placing off-page. An empty footprint
    takes the library symbol's default. `warnings` flags an explicit x/y off
    the page, a footprint the project's fp-lib-table cannot resolve, a
    reference already used elsewhere, and a label that will not reach a
    same-named local label on another sheet.
    `unit` places one unit of a multi-unit part (e.g. Valve:ECC83 has two
    triodes and a heater unit). Call again with the same reference and the
    next unit to add it to that part; `assignments` then name that unit's
    pins. get_symbol_pins lists which unit each pin belongs to.
    `mirror` with an explicit x/y draws the symbol flipped: "y" left/right (the
    second triode of a long-tailed pair facing the first), "x" top/bottom.
    `angle` (0/90/180/270, counter-clockwise) with an explicit x/y turns it,
    e.g. 90 lays a resistor or capacitor in line with a horizontal wire.
    `library_fields=True` puts Reference and Value where the library draws
    them (beside the body) rather than above and below the outermost pins.
    """
    index = symbol_index(_project_dir_of(path, project_dir))
    editor = SchematicEditor.load(path)
    at = (x, y) if x is not None and y is not None else None
    result = editor.place_symbol(
        index, lib_id, assignments, reference=reference, value=value, footprint=footprint, at=at,
        global_nets=global_nets, unit=unit, mirror=mirror, angle=angle, library_fields=library_fields,
    )
    editor.save()
    warning = footprint_warning(footprint_index(_project_dir_of(path, project_dir)), result["footprint"])
    if warning:
        result["warnings"].append(warning)
    result["schematic"] = str(editor.path)
    return result


@mcp.tool()
@tool_result
def label_pins(
    path: str,
    reference: str,
    assignments: dict[str, str],
    global_nets: list[str] | None = None,
    project_dir: str | None = None,
) -> dict:
    """Wire named pins of an already-placed symbol to nets.

    add_symbol_to_schematic only wires pins at the moment it places a symbol;
    use this for symbols already on the sheet, placed earlier or by hand
    (rotated and mirrored symbols included). `assignments` maps pin names or
    numbers to net names, same matching and the same power-symbol / global-label
    / local-label choice (`via`, `global_nets`) as add_symbol_to_schematic. Two
    pins given the same net name are connected. A pin that already has a wire,
    label, no-connect or another pin on it is left alone and listed under
    already_connected, since a second label would short two nets together.
    """
    index = symbol_index(_project_dir_of(path, project_dir))
    editor = SchematicEditor.load(path)
    result = editor.label_pins(index, reference, assignments, global_nets=global_nets)
    editor.save()
    result["schematic"] = str(editor.path)
    return result


@mcp.tool()
@tool_result
def set_symbol_fields(
    path: str,
    reference: str,
    fields: dict[str, str],
    project_dir: str | None = None,
) -> dict:
    """Set fields of an already-placed symbol: Value, Footprint, Datasheet, or any custom field (MPN, ...).

    Applies to every unit of a multi-unit part. Fields the symbol lacks are
    added hidden. Renaming via {"Reference": "J5"} updates KiCad's annotation
    record too and refuses a reference already in use on any sheet of the
    project. A Footprint that the
    project's fp-lib-table cannot resolve is written but reported in
    warnings, with the same footprint under a library that does resolve.
    """
    editor = SchematicEditor.load(path)
    result = editor.set_fields(
        reference, fields, footprints=footprint_index(_project_dir_of(path, project_dir)),
    )
    editor.save()
    result["schematic"] = str(editor.path)
    return result


@mcp.tool()
@tool_result
def remove_symbols(
    path: str,
    references: list[str],
    dry_run: bool = False,
    project_dir: str | None = None,
) -> dict:
    """Delete placed symbols from a .kicad_sch, with what was there only to connect them.

    Every unit of each part goes; on a sheet used more than once it goes
    from every use (reported in warnings). Also removed, and listed under
    cleaned_up: wire runs that end in nothing once the part is gone, and
    labels, power symbols, PWR_FLAGs, no-connects and junctions no longer
    reaching any pin. Anything still wired to another part or a sheet pin
    stays. Kept and reported instead: wiring that joins two net names
    (removing it would split those nets) and hierarchical labels (the parent
    sheet's pin refers to them). An unknown reference removes nothing.
    `dry_run` reports the same without writing.
    """
    editor = SchematicEditor.load(path)
    result = editor.remove_symbols(symbol_index(_project_dir_of(path, project_dir)), references)
    if not dry_run:
        editor.save()
    result["written"] = not dry_run
    result["schematic"] = str(editor.path)
    return result


@mcp.tool()
@tool_result
def disconnect_pins(
    path: str,
    reference: str,
    pin_numbers: list[str] | None = None,
    name_contains: str | None = None,
    dry_run: bool = False,
    project_dir: str | None = None,
) -> dict:
    """Take pins of an already-placed symbol off their nets; the symbol stays.

    Choose pins as for mark_pins_unused: exact pin_numbers, a case-insensitive
    name_contains, or both. Removed, listed under cleaned_up: the pin's
    no-connect flag, the wire run from it back to the first point where
    something else connects (another pin, a branch), and labels, power
    symbols, PWR_FLAGs and junctions that then reach no pin. Use it to free
    a pin for label_pins or mark_pins_unused, or to retire a net from a part
    that stays. A pin whose wiring carries the net on to other pins (a label
    on the pin with a wire beyond, two wires meeting on it, another part's
    pin) keeps it and is listed under still_connected, as is one of several
    stacked pins unless all are chosen. A pin number the part lacks changes
    nothing. `dry_run` reports without writing.
    """
    editor = SchematicEditor.load(path)
    result = editor.disconnect_pins(
        symbol_index(_project_dir_of(path, project_dir)), reference,
        pin_numbers=pin_numbers, name_contains=name_contains,
    )
    if not dry_run:
        editor.save()
    result["written"] = not dry_run
    result["schematic"] = str(editor.path)
    return result


@mcp.tool()
@tool_result
def rename_labels(path: str, renames: dict[str, str], dry_run: bool = False) -> dict:
    """Rename nets on a .kicad_sch by renaming their labels, e.g. {"IN3": "IN1", "IN4": "IN2"}.

    Every label of each name is renamed -- local, global and hierarchical --
    all at once, so a numbered series can shift onto itself and two names
    can swap. Refused, writing nothing: a name with no label on the sheet,
    and any rename that would join two nets (onto a name another label on
    the sheet keeps, onto a power net, or two names onto one). Only this
    sheet changes: warnings say when a global label's old name stays on
    other sheets or its new one is already there, and when a hierarchical
    label leaves the parent's sheet pin on the old name. `dry_run` reports
    without writing.
    """
    editor = SchematicEditor.load(path)
    result = editor.rename_labels(renames)
    if not dry_run:
        editor.save()
    result["written"] = not dry_run
    result["schematic"] = str(editor.path)
    return result


@mcp.tool()
@tool_result
def edit_notes(path: str, replacements: dict[str, str], dry_run: bool = False) -> dict:
    """Rewrite text in a sheet's notes -- free text and text boxes -- e.g. {"spare GPIO8, 9": "spare GPIO35-42"}.

    Each key is a fragment of one note (open_schematic lists them; line
    breaks are \\n), replaced by its value; the note keeps its uuid,
    position and look. Quote a whole note to replace all of it, or rewrite
    it to "" to remove it. All replacements apply to the text as it was, so
    two can swap. Refused, writing nothing: a fragment found in no note or
    more than once, and two overlapping in one note. A text box keeps its
    size, so warnings flag one whose text grew. Labels are not notes; nets
    are renamed with rename_labels. `dry_run` reports without writing.
    """
    editor = SchematicEditor.load(path)
    result = editor.edit_notes(replacements)
    if not dry_run:
        editor.save()
    result["written"] = not dry_run
    result["schematic"] = str(editor.path)
    return result


@mcp.tool()
@tool_result
def move_symbol_fields(
    path: str,
    reference: str,
    fields: dict[str, dict],
    unit: int | None = None,
) -> dict:
    """Move fields of an already-placed symbol, e.g. {"Reference": {"x": 120.65, "y": 60.96}, "Value": {"dy": 2.54}}.

    Per field: absolute `x`/`y` in sheet mm (either alone keeps the other),
    or a `dx`/`dy` offset from where it is, and optionally `orientation`,
    "horizontal" or "vertical" -- how the text reads on the sheet, whatever
    the symbol's rotation. Works on any field, hidden ones included. On a
    multi-unit part an absolute position needs `unit`; offsets apply to
    every unit unless one is given. The symbol is no longer marked
    autoplaced, so KiCad keeps the new spots. A spot off the drawing area
    or on the title block is written but warned. Nothing moves if any
    request is invalid.
    """
    editor = SchematicEditor.load(path)
    result = editor.move_fields(reference, fields, unit=unit)
    editor.save()
    result["schematic"] = str(editor.path)
    return result


@mcp.tool()
@tool_result
def route_nets(
    path: str,
    nets: list[str] | None = None,
    max_length: float | None = None,
    dry_run: bool = False,
    project_dir: str | None = None,
) -> dict:
    """Replace net labels with drawn wires -- the LAST step, after placement, labelling and ERC are done.

    Routing runs locally in this server; pass only the file. Every signal net
    connected purely by local labels is wired pin to pin around the parts
    and keeps one label with its name. Power nets, global/hierarchical labels
    and hand-drawn wiring are left alone. `nets` limits it to named nets;
    `max_length` (mm) keeps longer routes as labels. The result is checked
    with kicad-cli before writing -- identical netlist, no new ERC
    violations -- and discarded otherwise, leaving the file untouched.
    `dry_run` runs the same checks without writing.
    """
    return wiring.route_and_verify(
        install(), symbol_index(_project_dir_of(path, project_dir)), path,
        nets=nets, max_length=max_length, dry_run=dry_run,
    )


@mcp.tool()
@tool_result
def mark_pins_unused(
    path: str,
    reference: str,
    pin_numbers: list[str] | None = None,
    name_contains: str | None = None,
    annotate: str | None = None,
    project_dir: str | None = None,
) -> dict:
    """No-connect a set of an already-placed symbol's pins.

    Select pins by exact pin_numbers, by a case-insensitive substring of the
    pin's own name (name_contains="SD_" catches every SD-bus pin at once), or
    both. Pass annotate with the pin's real function (e.g. "/RES") to also
    place that text next to each marked pin -- useful when the symbol's pin
    name is generic or doesn't say what the net actually is.
    """
    index = symbol_index(_project_dir_of(path, project_dir))
    editor = SchematicEditor.load(path)
    marked = editor.mark_pins_unused(
        index, reference, pin_numbers=pin_numbers, name_contains=name_contains, annotate=annotate,
    )
    editor.save()
    return {"schematic": str(editor.path), "reference": reference, "marked_count": len(marked), "marked": marked}


@mcp.tool()
@tool_result
def rewire_power_symbol(path: str, old_lib_id: str, new_lib_id: str, project_dir: str | None = None) -> dict:
    """Repoint every instance of one power symbol to another, e.g. power:VDD to power:+3V3.

    Only succeeds when both symbols place their pin at the identical position --
    checked first, since otherwise the existing wire would no longer meet the
    new symbol's pin and the change would silently break the connection.
    """
    index = symbol_index(_project_dir_of(path, project_dir))
    editor = SchematicEditor.load(path)
    changed = editor.swap_power_symbol(index, old_lib_id, new_lib_id)
    editor.save()
    return {"schematic": str(editor.path), "old_lib_id": old_lib_id, "new_lib_id": new_lib_id, "changed_count": changed}


@mcp.tool()
@tool_result
def add_decoupling_capacitors(
    path: str,
    rails: list[str],
    value: str = "100nF",
    ground: str = "power:GND",
    project_dir: str | None = None,
) -> dict:
    """Add one decoupling capacitor per named power rail, each tied to ground.

    `rails` are power-symbol lib_ids such as ["power:+3V3", "power:+5V"]. Each
    capacitor is placed clear of existing content and wired rail-to-ground with
    its own wire -- not dependent on label matching.
    """
    index = symbol_index(_project_dir_of(path, project_dir))
    return _add_decoupling_capacitors(index, path, rails, value=value, ground=ground)


# --- escape hatch --------------------------------------------------------


# --- building a board -----------------------------------------------------


@mcp.tool()
@tool_result
def create_library_footprint(project_dir: str, library: str, name: str, pads: list[dict],
                             description: str = "", tags: str = "",
                             outline: dict | None = None) -> dict:
    """Write a footprint of plain pads into a project footprint library, with KiCad closed.

    For parts the stock libraries lack and that need no more than pads in the
    right places: transformer and choke wire pads, a custom connector, test
    points. Each pad is {"number", "x", "y", "size", "drill", "shape"} in mm,
    y pointing down: `size` one number or [x, y]; `drill` 0 or absent makes a
    surface pad on the front; `shape` circle, rect, oval or roundrect, by
    default a rectangle for pad "1" and round for the rest. `outline`
    {"x", "y", "width", "height"} draws the silkscreen box and a courtyard
    0.25 mm outside it; by default the box around the pads.

    Writes <library>.pretty/<name>.kicad_mod in the project folder and
    registers a new library in the project's fp-lib-table. Refused, writing
    nothing: a name the library has, and the nickname of a global library.
    Use it as footprint "<library>:<name>" in set_symbol_fields.
    """
    result = board_edit.create_footprint(install(), project_dir, library, name, pads,
                                         description=description, tags=tags, outline=outline)
    _FP_INDEX_CACHE.clear()
    return result


def _board_lock(board: str | Path) -> Path | None:
    """KiCad's lock beside `board` (~name.kicad_pcb.lck), present while a PCB editor has it open."""
    try:
        p = Path(board).resolve()
    except OSError:
        return None
    lock = p.with_name(f"~{p.name}.lck")
    return lock if lock.is_file() else None


def _refuse_if_open(board: str | Path) -> None:
    """Refuse to write a project file under a KiCad PCB editor that has its board open.

    KiCad keeps the project settings in memory and saves them back over the
    file, and reloading the board does not read them again.
    """
    lock = _board_lock(board)
    if lock is None:
        return
    try:
        holder = lock.read_text(encoding="utf-8").strip()
    except OSError:
        holder = ""
    raise ToolInputError(
        f"{Path(board).name} is open in a KiCad PCB editor (lock {lock.name}"
        + (f": {holder}" if holder else "") + "); the project file is not written under it.",
        remedy="Save and close KiCad, then retry; delete the lock only "
               "if KiCad is really closed and it was left by a crash.",
    )


def _live_for(board: str):
    """The board open in KiCad when it is the file `board`; None to edit the file.

    None too when KiCad holds the board open but cannot be reached now (busy,
    API server off, another board in the editor): the file is written and
    `alerts_board_edit` tells the user to reload it.
    """
    try:
        live = SESSION.board()
    except Exception:  # noqa: BLE001 - no KiCad, no editor: work on the file
        return None
    where = pcb_live.file_path(live)
    try:
        same = where is not None and Path(where).is_absolute() and Path(where).resolve() == Path(board).resolve()
    except OSError:
        same = False
    return live if same else None


def alerts_board_edit(fn):
    """Tell the person at the PC what a board edit leaves them to do: look at a
    failure, or reload a board whose file was written while KiCad had it open.
    A dry run changes nothing and says nothing.
    """
    signature = inspect.signature(fn)

    @functools.wraps(fn)
    def wrapper(*args, **kwargs) -> dict:
        call = signature.bind(*args, **kwargs).arguments
        if call.get("dry_run"):
            return fn(*args, **kwargs)
        board = Path(call.get("board") or Path(call["schematic"]).with_suffix(".kicad_pcb"))
        try:
            out = fn(*args, **kwargs)
        except Exception as exc:
            message = f"{fn.__name__} on {board.name} failed: {exc}"
            remedy = getattr(exc, "remedy", "")
            notify.show("KiCad MCP: board edit failed",
                        "\n\n".join(part for part in (message, remedy) if part))
            raise
        if not out.get("live") and _board_lock(board) is not None:
            message = (f"{board.name} was changed on disk while KiCad has it open. "
                       "In the PCB editor use File > Revert to reload it. "
                       "Do not save first: saving overwrites the change. "
                       "Reloading drops edits not saved in KiCad.")
            shown = notify.show("KiCad MCP: reload the board", message)
            out["kicad_reload"] = {"message": message, "alert_shown": shown}
        return out

    return wrapper


@mcp.tool()
@tool_result
@alerts_board_edit
def update_board_from_schematic(schematic: str, board: str | None = None) -> dict:
    """Bring a .kicad_pcb in line with its schematic: KiCad's "Update PCB from Schematic", on the file.

    `schematic` is the project's root .kicad_sch; `board` defaults to the
    .kicad_pcb of the same name beside it and is created when missing. Every
    symbol with a Footprint field gets its footprint, linked to the symbol, and
    every pad its net. Footprints already there keep their place (matched by
    symbol, then by reference); one whose Footprint field changed is swapped
    where it stood; ones whose symbol is gone are removed; new ones are parked
    in rows below the board for place_footprints. Tracks are left as they are.

    Returns the references added, replaced, updated and removed, plus
    `without_footprint` (empty Footprint field) and `unresolved` (the field
    names something no library has) -- those parts are not on the board.
    A board open in KiCad is written too and must be reloaded there (File > Revert);
    the user is alerted on screen.
    """
    sch = Path(schematic)
    return board_edit.update_from_schematic(install(), schematic, board)


def _place_live(live, board: str, placements: list[dict], drag_tracks: bool) -> dict:
    for i, spec in enumerate(placements):
        if "reference" not in spec:
            raise ToolInputError(f"Placement {i + 1} has no reference.",
                                 remedy='Each needs "reference" and any of "x"/"y", "angle", "side".')
        if ("x" in spec) != ("y" in spec):
            raise ToolInputError(f"{spec['reference']}: x and y go together.",
                                 remedy="Pass both, or neither to keep the position.")
        if spec.get("side") not in (None, "front", "back"):
            raise ToolInputError(f"{spec['reference']}: side is {spec['side']!r}.",
                                 remedy='Use "front" or "back".')
    try:
        rows, dragged = pcb_live.place(live, placements, drag_tracks)
    except ValueError as exc:
        raise ToolInputError(str(exc), remedy="Call list_footprints for the references it has.") from exc
    out = {"board": board, "live": True, "placed": rows}
    if drag_tracks:
        out["tracks_dragged"] = dragged
    return out


@mcp.tool()
@tool_result
@alerts_board_edit
def place_footprints(board: str, placements: list[dict], drag_tracks: bool = False) -> dict:
    """Move, turn and flip footprints on a .kicad_pcb.

    When `board` is the file open in KiCad's PCB editor the change is made
    there, live, as one undo step (save it from KiCad); otherwise the file is
    edited, and if KiCad has it open the user is alerted to reload it.

    Each placement is {"reference", "x", "y", "angle", "side"}: `x`/`y` in mm
    put the footprint's origin there (both or neither), `angle` in degrees
    counter-clockwise as KiCad shows it, `side` "front" or "back". With
    `drag_tracks` the track ends sitting on the footprint's pads move with
    them, so the routing stays joined (check the stretched tracks with
    run_drc); otherwise tracks stay put. On a file it returns each footprint's
    box (pads and graphics, without texts), which is what to check for overlaps.
    """
    live = _live_for(board)
    if live is not None:
        return _place_live(live, board, placements, drag_tracks)
    return board_edit.place_footprints(board, placements, drag_tracks)


@mcp.tool()
@tool_result
@alerts_board_edit
def add_board_footprint(board: str, lib_id: str, reference: str, x: float, y: float,
                        angle: float = 0.0, value: str | None = None) -> dict:
    """Put a footprint that has no schematic symbol on a .kicad_pcb: a mounting hole, a fiducial, a logo.

    It is marked "not in schematic", so update_board_from_schematic leaves it.
    `lib_id` is "Library:Name", e.g. "MountingHole:MountingHole_3.2mm_M3".
    """
    return board_edit.add_footprint(install(), board, lib_id, reference, x, y, angle=angle, value=value)


@mcp.tool()
@tool_result
@alerts_board_edit
def set_board_outline(board: str, x: float, y: float, width: float, height: float,
                      corner_radius: float = 0.0) -> dict:
    """Replace the outline of a .kicad_pcb with a rectangle on Edge.Cuts, in mm, its top left corner at (x, y).

    Every shape on Edge.Cuts goes, cutouts included. `corner_radius` rounds the corners.
    """
    return board_edit.set_outline(board, x, y, width, height, corner_radius=corner_radius)


@mcp.tool()
@tool_result
@alerts_board_edit
def extend_board(board: str, left: float = 0.0, right: float = 0.0, top: float = 0.0,
                 bottom: float = 0.0, zone_margin: float = 1.0, refill: bool = True) -> dict:
    """Make a .kicad_pcb bigger (or smaller) by moving the sides of its outline, in mm.

    `bottom=10` adds 10 mm at the bottom; negative values shrink. Footprints,
    mounting holes, tracks and drawings stay where they are. Copper zones and
    rule areas whose side runs along a moving board side, within `zone_margin`
    mm, follow it and keep their inset; the rest stay. Zones are refilled.

    The outline's straight sides move: segments, rectangles and polygons on
    Edge.Cuts. A rounded corner (an arc on a moving side) is refused; use
    set_board_outline with corner_radius then.

    When `board` is the file open in KiCad's PCB editor the change is made
    there, live, as one undo step (save it from KiCad); otherwise the file is
    edited, and if KiCad has it open the user is alerted to reload it.
    """
    moves = board_edit.edge_moves(left, right, top, bottom)
    live = _live_for(board)
    if live is not None:
        out = pcb_live.extend_board(live, moves, zone_margin=zone_margin, refill=refill)
        return {"board": str(Path(board).resolve()), "live": True, **out}
    return board_edit.extend_board(board, left, right, top, bottom, zone_margin=zone_margin, refill=refill)


@mcp.tool()
@tool_result
@alerts_board_edit
def set_net_classes(board: str, classes: list[dict]) -> dict:
    """Define net classes and the nets they take, in the project (.kicad_pro) beside a .kicad_pcb.

    Each class is {"name", "clearance", "track_width", "via_diameter",
    "via_drill", "nets"}: sizes in mm (absent ones stay as they were, or as
    Default has them); `nets` a list of net names or globs such as "HV_*" or
    "/Power supply/*", replacing the patterns the class had. Where two classes
    claim a net, the one listed first wins. A class named "Default" changes the
    class of every other net. Classes not named in the call are left alone.

    Returns which nets ended up in which class. route_board and DRC both use
    these widths and clearances. The board and project files are written, so a
    board open in KiCad's PCB editor is refused.
    """
    _refuse_if_open(board)
    return board_edit.set_net_classes(board, classes)


@mcp.tool()
@tool_result
@alerts_board_edit
def route_board(board: str, router: str = "grid", nets: list[str] | None = None,
                exclude: list[str] | None = None, first: list[str] | None = None,
                grid: float = 0.635, via_cost: float = 10.0,
                layer_cost: list[float] | None = None, allow_vias: bool = True,
                passes: int | None = None, edge_clearance: float | None = None,
                keep_existing: bool = False, threads: int | None = None,
                optimize: bool = True, timeout: float = 600.0, dry_run: bool = False) -> dict:
    """Autoroute a .kicad_pcb with the built-in grid router or with Freerouting.

    `router` is "grid" (built in, default) or "freerouting": Freerouting
    pushes and rips up tracks, so it completes dense SMD boards the grid router
    cannot. It needs Freerouting installed (kicad_status says; install_freerouting
    installs the latest). With it: every net is routed (`nets`, `exclude` and
    `first` are refused); without `keep_existing` all tracks are taken up first;
    `passes` caps its autorouter passes (default 100), `threads` its threads
    (default all cores), `optimize` False skips its optimizer pass, and
    `timeout` (s) stops it, losing the run. It follows net class widths,
    clearances and via sizes, not the .kicad_dru custom rules. The rest of
    this text is about the grid router.

    When `board` is the file open in KiCad's PCB editor the routing is planned
    on a copy and laid on the open board, live, as one undo step (save it from
    KiCad); otherwise the file is edited, and if KiCad has it open the user is
    alerted to reload it.

    Tracks get the width of their net class and keep its clearance (the larger
    of the two classes'), and the board's custom rules in the .kicad_dru beside
    it on top: clearance, physical_clearance and hole_clearance between nets
    and to holes, edge_clearance, track_width, and disallowed tracks or vias
    per layer and net. A rule whose condition uses something the reader does
    not model is skipped and listed in `rules_not_understood`.

    `nets` and `exclude` are names or globs. Without `keep_existing` the tracks
    the chosen nets have are taken up and routed again; with it they stay, and
    only what is missing is added, joining each net's islands of copper
    (pads and existing tracks) into one. The rest of the board is routed
    around. Short nets go first unless `first` names the ones to lead. `grid`
    in mm is the lattice tracks run on, at 45 degree steps: finer finds more
    ways through and takes longer. `layer_cost` is a cost per copper layer,
    front first ([3, 1] keeps tracks on the back where it can); `via_cost` is
    in mm of track; `allow_vias` False changes layer only at through-hole
    pads. `dry_run` reports what would be laid and writes nothing.

    Filled copper zones and track/via keepout areas constrain the search. If a
    pass fails, bounded retries rebuild the candidate from scratch, prioritize
    failed nets, vary the remaining net order, and keep the result with fewer
    failed connections (then lower estimated route cost). This can change paths
    between passes; it does not shove individual tracks interactively. There is
    no length or differential-pair tuning. Check the result with run_drc.
    """
    options = dict(nets=nets, exclude=exclude, first=first, grid=grid, via_cost=via_cost,
                   layer_cost=layer_cost, allow_vias=allow_vias, passes=passes,
                   edge_clearance=edge_clearance, keep_existing=keep_existing)
    if router == "freerouting":
        board_edit._check_freerouting_options(options)
        fr = dict(keep_existing=keep_existing, passes=passes, threads=threads,
                  optimize=optimize, timeout=timeout, dry_run=dry_run)
        live = _live_for(board)
        if live is not None:
            return board_edit.freeroute_live(live, Path(board).resolve(), **fr)
        return board_edit.freeroute(board, **fr)
    if router != "grid":
        raise ToolInputError(f"Unknown router {router!r}.", remedy="Use 'grid' or 'freerouting'.")
    live = _live_for(board)
    if live is not None:
        return board_edit.route_live(live, Path(board).resolve(), dry_run=dry_run, **options)
    return board_edit.route(board, dry_run=dry_run, **options)


def _server_from_env(environ: Mapping[str, str]) -> MCPServer:
    board_path = environ.get("KICAD_MCP_LIVE_BOARD")
    return mcp if board_path is None else live_board_server(board_path)


class _LiveBoardServer(MCPServer):
    async def call_tool(self, name: str, arguments: dict[str, Any], context=None):
        # Validate mutations before the SDK's argument model drops extra keys.
        if name == "place_footprints" and arguments.keys() - {"placements", "board", "drag_tracks"}:
            raise ToolError("Unexpected placement argument. Use placements, board, or drag_tracks.")
        return await super().call_tool(name, arguments, context)


def live_board_server(path: str) -> MCPServer:
    """Expose only inspection and footprint placement for one named live board."""
    if not Path(path).is_absolute():
        raise ToolInputError("KICAD_MCP_LIVE_BOARD must be an absolute path.")
    board = pcb_file.require_board_file(path)
    if board.suffix != ".kicad_pcb":
        raise ToolInputError("KICAD_MCP_LIVE_BOARD must resolve to a .kicad_pcb file.")
    server = _LiveBoardServer(name="kicad-live-board", version=mcp.version,
                       instructions="Inspect and place footprints on the configured open PCB. Save edits in KiCad.")

    def live_board():
        live = SESSION.board()
        where = pcb_live.file_path(live)
        if where is None or not Path(where).is_absolute():
            raise ToolInputError("Cannot determine the open PCB's file path.",
                                 remedy="Open a saved PCB within the configured scope.")
        try:
            current = Path(where).resolve(strict=True)
            saved = current.is_file()
        except (OSError, RuntimeError, ValueError) as exc:
            raise ToolInputError("Cannot resolve the open PCB to a saved file.",
                                 remedy="Open a saved PCB within the configured scope.") from exc
        if current != board:
            raise ToolInputError(f"The open PCB does not match the configured board {board.name}.",
                                 remedy="Open the configured board in KiCad.")
        if not saved:
            raise ToolInputError("The open PCB has no saved file at the configured path.",
                                 remedy="Save the configured board and retry.")
        return live, str(board)

    @server.tool()
    @tool_result
    def get_board_summary() -> dict:
        """Read the open PCB's identifying path, copper-layer count and item counts."""
        live, target = live_board()
        return {**pcb_live.summary(live), "board": target}

    @server.tool()
    @tool_result
    def list_footprints(reference: str | None = None, value: str | None = None, limit: int = 200) -> dict:
        """List footprints on the configured open PCB, filtered by reference or value glob."""
        live, target = live_board()
        return {**_filter_footprints(pcb_live.footprints(live), reference, value, limit), "board": target}

    @server.tool()
    @tool_result
    def list_nets(name: str | None = None, limit: int = 300) -> dict:
        """List nets on the configured open PCB, optionally filtered by a name glob."""
        live, target = live_board()
        return {**_filter_nets(pcb_live.nets(live), name, limit), "board": target}

    def place_scoped(placements: list[dict], requested: str | None, drag_tracks: bool) -> dict:
        if drag_tracks:
            raise ToolInputError("Scoped placement requires drag_tracks=False.")
        live, target = live_board()
        if requested is not None and requested != target:
            raise ToolInputError("The requested board does not match the open PCB.",
                                 remedy="Read the current board summary and confirm the intended board.")
        return _place_live(live, target, placements, drag_tracks=False)

    @server.tool()
    @tool_result
    def place_footprints(placements: list[dict], board: str | None = None,
                         drag_tracks: bool = False) -> dict:
        """Move, turn or flip footprints on the configured open PCB in one undo step.

        Each placement needs a reference and x/y in millimetres, a counter-clockwise
        angle in degrees, or a front/back side. Existing tracks stay put.
        If supplied, board must match the path returned by the board summary.
        """
        return place_scoped(placements, board, drag_tracks)

    return server


@mcp.tool()
@tool_result
def install_freerouting(force: bool = False) -> dict:
    """Install the latest Freerouting release, for route_board(router="freerouting").

    Downloads the CLI build for this platform (it brings its own Java) from
    github.com/freerouting/freerouting, checks it against the release's
    published SHA-256 and unpacks it in a folder of its own, one per version;
    route_board then uses the newest. Does nothing when the latest is already
    installed, unless `force`. kicad_status shows the installed and latest versions.
    """
    out = freerouting.install_latest(force=force)
    out["install_root"] = str(freerouting.install_root())
    inst = freerouting.find()
    if inst is not None and inst.source == "env":
        out["note"] = (f"KICAD_MCP_FREEROUTING is set, so route_board keeps using {inst.path}; "
                       "unset it to use this install.")
    return out


@mcp.tool()
@tool_result
@alerts_board_edit
def unroute_board(board: str, nets: list[str] | None = None) -> dict:
    """Remove tracks and vias from a .kicad_pcb: those of the nets matching `nets` (names or globs), or all of them.

    When `board` is the file open in KiCad's PCB editor they go from the open
    board, live, as one undo step; otherwise from the file, and if KiCad has it
    open the user is alerted to reload it.
    """
    live = _live_for(board)
    if live is not None:
        return {"board": board, "live": True, "removed": pcb_live.unroute(live, nets)}
    return board_edit.unroute(board, nets)


@mcp.tool()
@tool_result
def run_kicad_script(code: str, timeout: int = 30) -> dict:
    """Execute Python with the KiCad API pre-imported. Use this for anything the curated tools do not cover.

    Available names: `kicad` (live KiCad client), `board` (open board, or None),
    `connection_error` (why they are None, else None), `kipy`, `pcbnew`, and
    `sexpr` for KiCad file parsing.
    Print output is captured; assign to `result` to return a value.

    Group live edits into one undo step with `with board_commit("message"):` --
    it pushes on success and drops the commit if the block raises. In kipy
    0.7.1 and 0.8.0, KIID takes keywords only: `KIID(value="...")`, or reuse `item.id`.
    With KiCad closed, use `pcbnew.LoadBoard(path)` for file-based PCB work.
    To take items off such a board use `board.Delete(item)`, never `board.Remove(item)`:
    a removed item that Python later frees breaks pcbnew for the whole server process
    (every board tool then fails with SwigPyObject errors until the server restarts);
    the result reports `pcbnew_broken` if that happened.
    For DRC use the run_drc tool: pcbnew.WriteDRCReport segfaults outside the PCB
    editor, so here it raises instead.

    This runs arbitrary local code with your privileges. Do not import kipy.schematic - it is broken in kipy 0.7.1 and KiCad 10 has no schematic API anyway.
    """
    from .sandbox import run_script

    return run_script(code, timeout=timeout)


def main() -> None:
    # A native crash in pcbnew kills the process without a Python traceback, and
    # pcbnew's stripped frames make the core dump hard to read. faulthandler puts
    # the Python stack of every thread on stderr, i.e. in the MCP server log.
    faulthandler.enable(all_threads=True)
    server = _server_from_env(os.environ)
    server.run(transport="stdio")
    # After a pcbnew plot the interpreter never finishes exiting (KiCad 10.0.8,
    # native threads left behind), which leaves orphan server processes.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":  # pragma: no cover
    main()
