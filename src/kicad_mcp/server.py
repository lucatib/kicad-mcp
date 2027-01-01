"""MCP server exposing KiCad 10.

Tool design principle: a curated surface for the things people actually do,
plus `run_kicad_script` for everything else. Wrapping every API method one-to-one
would produce hundreds of tools and measurably worse tool selection; the escape
hatch gives full coverage without that cost.

Errors are returned as data, never raised as protocol errors. A model can act on
{"error": ..., "remedy": "open the PCB editor"}; it cannot act on a traceback.
"""

from __future__ import annotations

import asyncio
import faulthandler
import fnmatch
import functools
import inspect
import json
import os
import re
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any

from mcp.server.mcpserver import Context, Image, MCPServer
from mcp.types import ToolAnnotations

from . import freshness  # first: its snapshot of src/ is the code this process loads
from . import access, checkpoints, firmware, readback
from . import cli as kcli
from .altium import importer as _altium_importer
from . import board_import as _board_import
from . import easyeda as _easyeda_importer
from .eagle import importer as _eagle_importer
from .multisim import importer as _multisim_importer
from .orcad import importer as _orcad_importer
from .pdf import importer as _pdf_importer
from .image import importer as _image_importer
from . import datasheet as datasheet_mod
from . import analysis, board_edit, circuit, copper, fab, finishing, freerouting, ibom, lcsc_import, revdiff, parts, project, hierarchy, notify, pcb_common, pcb_file, pcb_live, selection, units
from .discovery import find_install, find_installs
from .editor import SchematicEditor, add_decoupling_capacitors as _add_decoupling_capacitors
from .errors import KicadMcpError, NoEditorOpenError, ToolInputError
from .footprints import FootprintIndex, footprint_warning
from .generator import generate_pinout_schematic
from .library import create_symbol
from .schematic import EDIT_LOCK as SCHEMATIC_EDIT_LOCK, Schematic, find_project_schematics, tool_writes
from .session import SESSION, Session, translate
from .symbols import SymbolIndex
from . import draw, legibility, pcb_view, sexpr, tidy, tidy_view, wiring
from . import change as change_mod
from . import moves as moves_mod

mcp = MCPServer(
    name="kicad",
    version="0.6.0",
    instructions=(
        "Tools for KiCad 10. Live PCB access needs KiCad running with the PCB "
        "editor open; schematic tools work on files and need neither. "
        "Call kicad_status first if anything is unexpected. "
        "Pass on to the user at once what a result carries in pass_on_to_the_user; enable_dialogs shows it on their screen instead. "
        "All PCB dimensions are millimetres. "
        "A board edit written to the file while KiCad has the board open returns "
        "kicad_reload: pass its message on to the user. "
        "Read designs through these tools, not through exported PDFs or images: "
        "the tools give exact nets, pins and values. To understand what a design does "
        "(its supplies, blocks and buses) start with explain_circuit. For questions about parts and "
        "nets ('what is around the shunt', 'which parts set the buck's output') use "
        "find_parts to locate parts by description, value or value range, and "
        "circuit_around to see what is wired to a part or net; schematic_netlist "
        "is the whole design at once. "
        "route_board autoroutes with a built-in grid router or, with "
        "router='freerouting', with Freerouting (better on dense boards); "
        "kicad_status says whether Freerouting is installed and up to date, "
        "and install_freerouting installs the latest release. "
        "For production files use export_manufacturing: one call writes the "
        "complete package (Gerbers, drill with map and report, BOM, positions, "
        "assembly PDFs, KiKit panel, schematic PDF, zip); do not assemble it from "
        "export_pcb calls. Check with run_drc (schematic_parity) and check_dfm first. "
        "For real parts, stock and prices use search_parts, assign_lcsc_parts and "
        "price_bom; a part missing from KiCad's libraries comes in whole (symbol, "
        "footprint, 3D) with import_lcsc_part, and read_datasheet reads a part's "
        "datasheet (text, search, pages as pictures). Altium and OrCAD Capture designs convert with import_altium and import_orcad, Eagle and EasyEDA schematics with their board with import_eagle and import_easyeda, NI Multisim ones with import_multisim; boards without a schematic (Eagle, EasyEDA, PADS, Allegro) with import_board; a schematic that exists only as a PDF (from any CAD program) with import_pdf, and one that exists only as a picture or scanned PDF with import_image or import_pdf_image. "
        "To draw a circuit: draw_circuit, all its parts in one call, each with its block (one per function). "
        "A sheet is done when schematic_audit's legibility has no overlaps and nothing backwards, and its picture looks right. "
        "To tidy a drawn schematic sheet: schematic_audit, then redraw_nets or move_symbols. "
        "To re-place its parts: auto_layout_schematic mode='rails' (supplies up, ground down, also by hand), "
        "with blocks. Draw supplies and grounds as power symbols, not labels. "
        "To finish a routed board: add_teardrops, tune_length. To see what changed between "
        "two revisions (files or git revisions) use diff_revisions. "
        "New projects start with create_project. "
        "To photograph a real board from a phone, show board_scan_guide, then start_board_scan (the operator opens "
        "its link or scans the QR code). For each face: capture_board_face of the whole face, review_board_face to "
        "accept it, then, for tracks and markings, guide_board_face (first tell the operator to hold the phone "
        "close; pass a short wait_s and call it again, so that you can still answer them), then "
        "combine_board_photos with sources the close-ups, onto the whole picture, detail=2. Then stop_board_scan. "
        "To reverse engineer a board without documentation, square its photos with prepare_board_photos, then call "
        "next_board_step until it says draw: it leads, asking for one thing at a time; then generate_schematic_from_model and "
        "generate_board_from_model. By hand: record parts and connections with "
        "update_board_model (photo readings are guesses, multimeter readings facts), let trace_board_tracks read the face without parts, check the "
        "other tracks you follow on view_board_photo with "
        "propose_connections_from_photo, read a "
        "multimeter's table with import_continuity_table, and see what "
        "is left to measure with check_board_model; generate_schematic_from_model draws it in KiCad. "
        "To judge how a supplier assembled boards, prepare their photos with prepare_board_photos, then with the "
        "design use check_board_assembly and review_board_assembly (pass what you read: polarity marks, bridges, "
        "solder), without it compare_board_assemblies across several boards; score_assembly_batch scores suppliers."
    ),
)

# What each tool does to the user's files, for clients that ask before acting
# (MCP tool annotations). "Destructive" means it can change or remove what is
# already there, not only add; "open world" means it reaches the internet.
def _hints(read_only: bool, destructive: bool = False, idempotent: bool = False, web: bool = False) -> ToolAnnotations:
    return ToolAnnotations(read_only_hint=read_only, destructive_hint=destructive,
                           idempotent_hint=idempotent, open_world_hint=web)


READ = _hints(True, idempotent=True)                       # reads only (temp files at most)
READ_WEB = _hints(True, idempotent=True, web=True)         # reads, and asks parts distributors
OUTPUT = _hints(False, idempotent=True)                    # writes reports and exports, not the design
ADD = _hints(False)                                        # adds to a design, changes nothing there
ADD_WEB = _hints(False, web=True)                          # the same, and reaches the internet
EDIT = _hints(False, destructive=True)                     # changes or removes what is in a design
SET = _hints(False, destructive=True, idempotent=True)     # sets a design to a given state
EDIT_WEB = _hints(False, destructive=True, web=True)       # changes a design with data from LCSC
INSTALL = _hints(False, idempotent=True, web=True)         # downloads a tool for the server
SCRIPT = _hints(False, destructive=True, web=True)         # arbitrary Python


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


def import_policy(report):
    """Keep public imports usable. Internal agents must repair conversion gaps."""
    if not isinstance(report, dict):
        return report
    internal = os.getenv("KICAD_MCP_IMPORT_MODE") == "internal"
    gaps = [k for k in ("issues", "not_converted", "approximations", "to_review", "needs_reading",
                        "unmapped_footprints", "error") if report.get(k) and
            (not isinstance(report[k], dict) or report[k].get("count", 1))]
    if (report.get("geometry_3d") or {}).get("losses"):
        gaps.append("geometry_3d.losses")
    if report.get("aligned") is False:
        gaps.append("alignment")
    for key in ("errors", "warnings"):
        if (report.get("board_import") or {}).get(key):
            gaps.append("board_import." + key)
    blocked = internal and bool(gaps)
    return {**report, "import_policy": {
        "mode": "internal" if internal else "public", "gaps": gaps, "blocked": blocked,
        "instruction": ("Stop here. Fix the MCP, test and repeat the import before proceeding."
                        if blocked else "Complete with available tools and disclose limitations and source disagreements.")}}


def tool_result(fn):
    """Convert exceptions into structured, actionable tool output.

    An error from a server whose source changed on disk after it started also
    says so: the error may be one the code on disk already fixes.
    """

    @functools.wraps(fn)
    def wrapper(*args, **kwargs) -> dict:
        result = invoke(*args, **kwargs)
        if fn.__name__ in {"import_altium", "import_orcad", "import_eagle", "import_easyeda", "import_multisim", "import_board", "import_pdf", "import_image", "import_pdf_image"}:
            return import_policy(result)
        if tool_writes.get() is None:       # the outer call: what was said meanwhile goes out with it
            body = next((r for r in result if isinstance(r, dict)), None) if isinstance(result, (list, tuple)) else result
            if isinstance(body, dict) and (said := notify.waiting()):
                body["pass_on_to_the_user"] = said
        return result

    def invoke(*args, **kwargs):
        try:
            access.check_call(fn, args, kwargs)
            # Nested tools contribute their saves to the outer call's single alert.
            if tool_writes.get() is not None:
                return fn(*args, **kwargs)
            writes = set()
            token = tool_writes.set(writes)
            try:
                result = fn(*args, **kwargs)
            finally:
                tool_writes.reset(token)
            if writes and isinstance(result, dict) and "error" not in result and "kicad_reload" not in result:
                result.update(notify.schematic_notice(writes))
            return result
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


def schematic_edit(fn):
    """Run a tool that writes schematics while holding the edit lock: one such edit at a time."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with SCHEMATIC_EDIT_LOCK:
            return fn(*args, **kwargs)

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


# --- environment ---------------------------------------------------------


@mcp.tool(annotations=READ)
@tool_result
def kicad_status() -> dict:
    """Report the KiCad environment: install, versions, live connection, which capabilities are available, and whether this server still runs the code on disk (`server.code`). Call this first when anything behaves unexpectedly."""
    out: dict[str, Any] = {"access": access.describe(), "dialogs": notify.dialogs()}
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
    out["ngspice"] = analysis.find_ngspice()
    from . import board_scan  # noqa: PLC0415
    out["ffmpeg"] = board_scan.find_ffmpeg()
    out["kikit"] = fab.find_kikit()
    out["parts_providers"] = {
        name: ("ready" if ok else "not configured: " + parts.REMEDY[name])
        for name, ok in parts.configured().items()}
    out["capabilities"] = {
        "live_pcb": out["live"].get("board_open", False),
        "headless_pcb": out["pcbnew"]["available"],
        "schematic_files": True,
        "schematic_ipc": False,
        "freerouting": out["freerouting"]["installed"] is not None,
        "spice": out["ngspice"] is not None,
        "board_scan": out["ffmpeg"] is not None,
        "panelize": out["kikit"] is not None,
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


@mcp.tool(annotations=READ)
@tool_result
@_with_path_doc
def get_board_summary(path: str | None = None) -> dict:
    """Summarise a board: name, layer count, item counts, title block, and origin. A cheap orientation call before more specific queries. For the board open in KiCad, `path` is its full file path (null if it was never saved), ready to pass to tools that take a path."""
    if path:
        return pcb_file.summary(path)
    board, saved = SESSION.board_with_path()
    return {**pcb_live.summary(board), "path": str(saved) if saved else None}


@mcp.tool(annotations=READ)
@tool_result
@_with_path_doc
def list_footprints(reference: str | None = None, value: str | None = None,
                    limit: int = 200, path: str | None = None) -> dict:
    """List footprints on a board. Filter with glob patterns on reference (e.g. 'R*') or value (e.g. '10k'). Positions are millimetres."""
    rows = pcb_file.footprints(path) if path else pcb_live.footprints(SESSION.board())
    items = [r for r in rows if _match(r["reference"], reference) and _match(r["value"], value)]
    items.sort(key=lambda d: d["reference"])
    return _cap(items, limit)


@mcp.tool(annotations=READ)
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


@mcp.tool(annotations=READ)
@tool_result
@_with_path_doc
def list_nets(name: str | None = None, limit: int = 300, path: str | None = None) -> dict:
    """List nets on a board, optionally filtered by a glob pattern on the net name."""
    rows = pcb_file.nets(path) if path else pcb_live.nets(SESSION.board())
    items = [r for r in rows if _match(r["name"], name)]
    items.sort(key=lambda d: d["name"])
    return _cap(items, limit)


@mcp.tool(annotations=READ)
@tool_result
@_with_path_doc
def get_layers(path: str | None = None) -> dict:
    """List the board's enabled, visible, and active layers with their names."""
    if path:
        return pcb_file.layers(path)
    return pcb_live.layers(SESSION.board())


@mcp.tool(annotations=READ)
@tool_result
@_with_path_doc
def get_stackup(path: str | None = None) -> dict:
    """The board's physical stackup: layer order, materials, and thicknesses."""
    if path:
        return pcb_file.stackup(path)
    return pcb_live.stackup(SESSION.board())


@mcp.tool(annotations=READ)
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


@mcp.tool(annotations=READ)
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


@mcp.tool(annotations=READ)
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


@mcp.tool(annotations=READ)
@tool_result
@_with_path_doc
def list_tracks_vias(net: str | None = None, limit: int = 300,
                     path: str | None = None) -> dict:
    """List tracks and vias on a board, optionally filtered by net name."""
    rows = pcb_file.tracks_vias(path) if path else pcb_live.tracks_vias(SESSION.board())
    return _cap([r for r in rows if not net or _match(r["net"], net)], limit)


@mcp.tool(annotations=READ)
@tool_result
@_with_path_doc
def list_zones(limit: int = 100, path: str | None = None) -> dict:
    """List copper zones on a board with their nets and layers."""
    rows = pcb_file.zones(path) if path else pcb_live.zones(SESSION.board())
    return _cap(rows, limit)


@mcp.tool(annotations=READ)
@tool_result
def view_pcb_net(path: str, net: str, layer: str | None = None):
    """Show a cropped routing image of an exact net on a saved PCB.

    Use list_nets to discover full net names. Optionally select a copper
    layer such as F.Cu. Other routing in the crop is shown in grey.
    """
    source = kcli._require_file(path, ".kicad_pcb")
    info, png = pcb_view.net_image(source, net, layer)
    return [info, Image(data=png, format="png")]


# --- schematic (file-based) ---------------------------------------------


@mcp.tool(annotations=READ)
@tool_result
def open_schematic(path: str) -> dict:
    """Open a .kicad_sch file and summarise it: title block, counts, child sheets, and the text of its notes. Works with KiCad closed - schematic access is file-based because KiCad 10 has no schematic IPC API."""
    return Schematic.load(path).summary()


@mcp.tool(annotations=READ)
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


@mcp.tool(annotations=READ)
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


@mcp.tool(annotations=READ)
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
    parsed = _read_schematic_netlist(path, variant)
    if "error" in parsed:
        return parsed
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


def _read_schematic_netlist(path: str, variant: str | None) -> dict:
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-netlist-") as tmp:
        result = kcli.export_netlist(install(), path, output=Path(tmp) / "netlist.xml", variant=variant)
        if not result.get("output_file"):
            return {"error": "NetlistFailed", "message": result.get("stderr") or result.get("stdout"),
                    "remedy": "Check the schematic path and that the file is valid."}
        return kcli.parse_kicadxml_netlist(result["output_file"])


@mcp.tool(annotations=READ)
@tool_result
def schematic_pin_map(path: str, reference: str, variant: str | None = None,
                      match: str | None = None, max_peers: int = 10) -> dict:
    """Map a component's netlisted pins to nets and peer pins.

    Use a full reference such as U1. Pin names come from the schematic
    symbol. Use `match` to filter by pin number, pin name or net (case-insensitive
    glob, e.g. GPIO*). Only pins present in the KiCad netlist are shown.
    Each pin lists at most `max_peers` peers, with `peer_count` the total:
    ground and supply nets reach hundreds of pins.
    """
    from fnmatch import fnmatchcase

    pattern = match.casefold() if match else None
    data = _read_schematic_netlist(path, variant)
    if "error" in data:
        return data
    component = next((c for c in data["components"] if c["reference"] == reference), None)
    if component is None:
        raise ToolInputError(f"Component {reference!r} was not found in the schematic netlist.")
    pins = []
    for net in data["nets"]:
        for node in net["nodes"]:
            if node["reference"] != reference:
                continue
            candidates = (node["pin"], node["function"], net["name"], net["name"].rsplit("/", 1)[-1])
            if pattern is None or any(fnmatchcase(value.casefold(), pattern) for value in candidates):
                peers = [peer for peer in net["nodes"] if peer != node]
                row = {"pin": node["pin"], "name": node["function"], "net": net["name"],
                       "peers": peers[:max_peers], "peer_count": len(peers)}
                if len(peers) > max_peers:
                    row["peers_truncated"] = True  # a rail or ground: the rest is on the same net
                pins.append(row)
    pins.sort(key=lambda row: (0, int(row["pin"])) if row["pin"].isdigit() else (1, row["pin"]))
    return {"reference": reference, "pins": pins}


@mcp.tool(annotations=READ)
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


@mcp.tool(annotations=READ)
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


@mcp.tool(annotations=OUTPUT)
@tool_result
def run_erc(path: str, severity_all: bool = False) -> dict:
    """Run Electrical Rules Check on a schematic via kicad-cli and return the report. A non-zero violation count is a result, not a failure."""
    return kcli.run_erc(install(), path, severity_all=severity_all)


@mcp.tool(annotations=OUTPUT)
@tool_result
def run_drc(path: str, violation_type: str | None = None, severity: str | None = None,
            limit: int = 100, schematic_parity: bool = False, refill_zones: bool = False) -> dict:
    """Run Design Rules Check on a .kicad_pcb file via kicad-cli.

    Returns counts over the whole report -- by type (e.g. invalid_outline,
    clearance) and by severity -- plus unconnected and schematic-parity counts,
    and a list of violations capped at `limit`. Narrow the list with
    `violation_type` (glob, e.g. 'invalid_outline' or 'silk_*') and `severity`
    ('error' or 'warning'). The full JSON stays in `report_file`.
    `schematic_parity` also checks the board against the schematic (missing
    or extra footprints, net and field mismatches: `schematic_parity_by_type`).
    If kicad-cli cannot load a sheet (missing, newer format, invalid content)
    it would silently leave it out, so parity is not run: the counts are null
    and `schematic_parity_unavailable` names the sheets.
    `refill_zones` refills zones first, as KiCad's DRC dialog can.
    """
    return kcli.pcb_drc(install(), path, violation_type=violation_type,
                        severity=severity, limit=limit, schematic_parity=schematic_parity,
                        refill_zones=refill_zones)


@mcp.tool(annotations=OUTPUT)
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
    path = str(kcli._require_file(path, ".kicad_pcb"))
    result = kcli.render_pcb(install(), path, output=output, side=side, width=width,
                             height=height, quality=quality, rotate=rotate, zoom=zoom,
                             perspective=perspective, variant=variant)
    if inline and result.get("output_file"):
        return [result, Image(path=result["output_file"])]
    return result


@mcp.tool(annotations=READ)
@tool_result
def check_board_assembly(source: str, path: str, refs: list[str] | None = None,
                         compare: bool = True) -> list[dict | Image]:
    """Check photos of an assembled board against its design: parts missing, moved or turned.

    `source` is the output folder of prepare_board_photos (photos of the front, and of the back if it has
    parts, prepared with board_size_mm as the board's outline), `path` the .kicad_pcb. Each part gets a
    verdict: ok, missing, moved (`shift_mm` along the board's x and y), turned (`turn_deg`), unsure,
    fitted_but_dnp or not_visible; `to_check` lists all but ok. Works on green, blue or red boards.

    Sheets come back for those parts and for every part with a polarity: the photo with its pads (yellow),
    body (blue) and pin 1 (red) as designed, beside KiCad's 3D picture of the design (`compare`). Look at
    them for what colour cannot tell: a diode or chip the wrong way round, a wrong part, a solder bridge.
    `refs` makes sheets of those parts only. It sees bodies, not joints. Changes nothing.
    """
    from . import assembly_check  # noqa: PLC0415
    inst = None
    if compare:
        try:
            inst = install()
        except KicadMcpError:
            inst = None
    out, sheets = assembly_check.inspect(source, path, refs, compare, inst)
    return [out, *(Image(data=s, format="jpeg") for s in sheets)]


@mcp.tool(annotations=OUTPUT)
@tool_result
def review_board_assembly(source: str, path: str, readings: list[dict] | None = None,
                          output_dir: str | None = None, board: str | None = None,
                          supplier: str | None = None) -> list[dict | Image]:
    """Judge how well one board was assembled against its design: a report with a score and an annotated picture.

    `source` is the output folder of prepare_board_photos (board_size_mm as the design's outline), `path`
    the .kicad_pcb. Each finding has a kind, a status (defect, pass, unknown; refuted for a reading the photo
    contradicts), a confidence and where it is (at_mm, box_mm, in mm of that face's picture). Found by the
    program: parts missing, moved, turned or fitted where the design says DNP (as check_board_assembly), and
    bridges between pins of a part with several pins, where one gap shows solder and the others mask.
    Polarity and solder are read by you, on check_board_assembly's sheets or view_board_photo, and checked
    here against the design and the photo; pass them as `readings`:
      {"kind": "polarity", "ref": "D1", "mark_mm": [x, y], "means": "cathode"|"positive"|"negative"|"pin1"}
        (mark_mm null when no mark is seen; means defaults to cathode for D/LED, pin1 for chips),
      {"kind": "bridge", "pads": ["U1.3", "U1.4"]}, {"kind": "solder", "pads": ["U1.5"], "seen":
      "none"|"too_much"|"good"}, {"kind": "tombstone", "ref": "C3"}.
    A polarised part with no reading stays unknown, never pass. Writes <board>.json and <board>-<face>.jpg to
    output_dir (default: an assembly folder in source); `supplier` groups boards in score_assembly_batch.
    """
    from . import assembly_review  # noqa: PLC0415
    out, pictures = assembly_review.review(source, path, readings, output_dir, board, supplier)
    return [out, *(Image(data=p, format="jpeg") for p in pictures)]


@mcp.tool(annotations=OUTPUT)
@tool_result
def compare_board_assemblies(sources: list[str], labels: list[str] | None = None, parts: list[dict] | None = None,
                             path: str | None = None, readings: list[dict] | None = None,
                             output_dir: str | None = None, supplier: str | None = None) -> list[dict | Image]:
    """Compare photos of boards of the same model without their design: what differs, board by board.

    `sources` are prepare_board_photos folders, one per board, the first the reference; `labels` name them.
    The photos are laid over each other and every place where one board differs from the others is reported
    in mm of that board's own picture. With three boards or more, a board that differs where the others
    agree is the odd one out (odd_one_out: true, and it costs score); with two, a difference belongs to
    neither. Never a verdict on which board is right. Parts whose place is known, from `parts`
    ([{"ref", "face", "at_mm", "size_mm": [along x, along y], "package"}], in mm of the first board's
    picture) or from a board model at `path`, are also compared: there or not, turned half round, skewed,
    and against their own symmetry (a tombstone). `readings` are what you saw on a board, checked against the
    same place on the others: {"board", "kind": "bridge", "face", "between_mm": [[x, y], [x, y]]},
    {"board", "kind": "tombstone", "ref" or "at_mm"}, {"board", "kind": "polarity", "ref" or "at_mm",
    "mark_mm"}, in mm of that board's picture. Writes a report and annotated pictures per board and scores
    the batch.
    """
    from . import assembly_compare  # noqa: PLC0415
    out, pictures = assembly_compare.compare(sources, labels, parts, path, readings, output_dir, supplier)
    return [out, *(Image(data=p, format="jpeg") for p in pictures[:8])]


@mcp.tool(annotations=READ)
@tool_result
def score_assembly_batch(reports: list[str], supplier: str | None = None) -> dict:
    """Score suppliers from the reports of review_board_assembly and compare_board_assemblies.

    `reports` are the .json files, one per board; boards are grouped by the supplier each report names, or
    all under `supplier`. For each: mean and worst score, share of boards without defects, defects per
    board, faults by kind, and `seen`, the share of checks the photos settled: a high score on little seen
    says little. With several suppliers, a ranking. Changes nothing.
    """
    from . import assembly_quality  # noqa: PLC0415
    return assembly_quality.batch(reports, supplier)


@mcp.tool(annotations=OUTPUT)
@tool_result
def export_bom(path: str, output: str | None = None, variant: str | None = None) -> dict:
    """Export a Bill of Materials from a schematic to CSV via kicad-cli.

    `variant` exports the BOM of one design variant (its not-fitted parts are
    marked DNP); call list_variants first for the names. Without it, the
    default variant, i.e. the design as drawn.
    """
    return kcli.export_bom(install(), path, output, variant=variant)


@mcp.tool(annotations=READ)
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


@mcp.tool(annotations=OUTPUT)
@tool_result
def export_schematic(path: str, fmt: str = "pdf", output: str | None = None,
                     variant: str | None = None) -> dict:
    """Plot a schematic to pdf, svg, dxf, ps, or hpgl via kicad-cli. `variant` (see list_variants) plots that design variant."""
    return kcli.export_plot(install(), path, fmt, output, variant=variant)


NETLIST_FORMATS = ("kicadxml", "kicadsexpr", "spice", "spicemodel", "cadstar", "orcadpcb2", "pads", "allegro")


@mcp.tool(annotations=OUTPUT)
@tool_result
def export_netlist(path: str, fmt: str = "kicadxml", output: str | None = None,
                   variant: str | None = None) -> dict:
    """Write the netlist of a schematic (the root sheet covers the whole hierarchy) via kicad-cli.

    `fmt`: kicadxml, kicadsexpr, spice, spicemodel, cadstar, orcadpcb2, pads
    or allegro -- for another EDA tool, a simulator, or a test-fixture house.
    To read the design yourself use schematic_netlist; this is for a file.
    """
    if fmt not in NETLIST_FORMATS:
        raise ToolInputError(f"Unknown netlist format {fmt!r}.", remedy="Use one of: " + ", ".join(NETLIST_FORMATS))
    src = Path(path)
    ext = {"kicadxml": ".net.xml", "kicadsexpr": ".net", "spice": ".cir", "spicemodel": ".lib",
           "cadstar": ".frp", "orcadpcb2": ".net", "pads": ".asc", "allegro": ".txt"}[fmt]
    out = output or str(src.with_name(f"{src.stem}-{fmt}{ext}"))
    result = kcli.export_netlist(install(), path, out, fmt, variant=variant)
    if result.get("output_file"):
        result["preview"] = Path(out).read_text(encoding="utf-8", errors="replace")[:4000]
    return result


@mcp.tool(annotations=OUTPUT)
@tool_result
def export_pcb(board: str, fmt: str, output: str | None = None, layers: list[str] | None = None,
               variant: str | None = None, options: dict | None = None) -> dict:
    """Export a .kicad_pcb with any of kicad-cli's board exporters. Works with KiCad closed.

    `fmt`: gerbers, drill, pos (pick and place), ipc2581, odb (ODB++), step,
    stpz, glb, stl, vrml, brep, ply, xao, u3d, 3dpdf, svg, pdf, dxf, ps,
    gencad, ipcd356 (bare-board test netlist), stats (board statistics).

    Files go to `<board folder>/fab/` unless `output` says where: a folder for
    gerbers and drill; for svg/pdf/dxf/ps a file named .svg/.pdf/... gets
    every layer on one sheet, anything else is a folder of one file per layer.
    `layers` (untranslated names, e.g. ["F.Cu", "F.Mask", "Edge.Cuts"]) is
    needed for the plots; gerbers default to every layer a fab uses.
    `options` are kicad-cli's own flags for that exporter without the dashes,
    e.g. {"format": "csv", "units": "mm", "side": "front"} for pos,
    {"include-tracks": true, "include-zones": true} for step,
    {"excellon-separate-th": true, "generate-map": true} for drill,
    {"black-and-white": true, "mirror": true} for a pdf. An option this
    KiCad does not have is refused and the ones it has are listed.
    For a complete fab order use export_manufacturing instead.
    """
    return fab.export_pcb(install(), board, fmt, output, layers=layers, variant=variant, options=options)


UNREACHABLE_EDITOR = ("KiCad holds this board open (lock file present) but this server cannot reach "
                      "that editor (IPC off, another KiCad, or a lock left by a crash), so unsaved "
                      "changes there could not be checked. The package was made from the saved file.")


def _live_snapshot(live, board: str) -> str:
    """The open board in KiCad's file format, without touching the editor's own file."""
    if hasattr(live, "get_as_string"):
        return live.get_as_string()
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-export-") as tmp:
        snapshot = Path(tmp) / Path(board).name
        live.save_as(str(snapshot), include_project=False)  # a copy: the editor keeps its file
        return snapshot.read_text(encoding="utf-8-sig")


_SERIALISATION_ONLY = {"version", "generator", "generator_version"}


def _comparable(board_tree):
    """A parsed board without what only the way it was written adds.

    KiCad's get_as_string gives every footprint its own version and generator,
    which a saved .kicad_pcb has only once, at the top.
    """
    for fp in sexpr.children(board_tree, "footprint"):
        fp[:] = [c for c in fp
                 if not (isinstance(c, list) and c and str(c[0]) in _SERIALISATION_ONLY)]
    return board_tree


def _unsaved_by_footprints(live, board: str) -> list[str] | None:
    """Coarser check when no snapshot can be taken: footprint placement and track count."""
    diffs = []
    try:
        mine = {r["reference"]: r for r in pcb_live.footprints(live)}
        saved = {r["reference"]: r for r in pcb_file.footprints(board)}
    except Exception:  # noqa: BLE001 - cannot tell: say nothing rather than block
        return None
    for ref in sorted(set(mine) | set(saved)):
        a, b = mine.get(ref), saved.get(ref)
        if a is None or b is None:
            diffs.append(f"{ref} only {'in the editor' if a else 'in the file'}")
            continue
        pa, pb = a["position"], b["position"]
        if (abs(pa["x"] - pb["x"]) > 1e-3 or abs(pa["y"] - pb["y"]) > 1e-3
                or abs((a["rotation"] - b["rotation"]) % 360) > 1e-3 or a["layer"] != b["layer"]):
            diffs.append(f"{ref} moved")
    try:
        live_tracks = len(live.get_tracks()) + len(live.get_vias())
        file_tracks = len(pcb_file.tracks_vias(board))
        if live_tracks != file_tracks:
            diffs.append(f"{live_tracks} tracks and vias in the editor, {file_tracks} in the file")
    except Exception:  # noqa: BLE001
        pass
    return diffs


def _unsaved_changes(board: str) -> list[str] | None:
    """What the board open in KiCad has that its saved file has not; None when it cannot be told.

    The whole board is compared when KiCad can hand over a copy of it; with an
    older kipy or a failing call the footprint and track check is used instead,
    rather than refusing the export.
    """
    live = _live_for(board)
    if live is None:
        return None
    try:
        live_board = _comparable(sexpr.parse(_live_snapshot(live, board)))
        saved_board = _comparable(sexpr.parse(Path(board).read_text(encoding="utf-8-sig")))
    except Exception:  # noqa: BLE001 - fall back to the coarser check
        return _unsaved_by_footprints(live, board)
    return [] if live_board == saved_board else ["the board in the editor differs from the saved file"]


@mcp.tool(annotations=OUTPUT)
@tool_result
def export_manufacturing(board: str, output_dir: str | None = None, fab_house: str | None = None,
                         variant: str | None = None, check_drc: bool = True,
                         allow_drc_errors: bool = False, assembly: bool = True,
                         assembly_pdfs: bool = True, panel: bool | str | dict | None = None,
                         schematic_pdf: bool = True, make_zip: bool = True, revision: str | None = None,
                         step: bool = False, ipc2581: bool = False, odb: bool = False,
                         interactive_bom: bool = True,
                         rotation_offsets: dict[str, float] | None = None,
                         fixture: bool | dict[str, float] | None = None) -> dict:
    """Make the complete production file set of a .kicad_pcb -- PCB, panel and assembly -- ready to send. Works with KiCad closed.

    The default is a complete production set, beside the board:
      fabrication/gerber/      Gerbers of every fab layer (copper incl. inner,
                               mask, paste, silk with mask subtracted, outline;
                               zones refilled), PTH and NPTH Excellon in mm,
                               PDF drill maps, drill report, Gerber job file
      fabrication/assembly/    <board>_bom.csv (References, Value, Footprint,
                               Qty, Description, MPN, Note, DNP -- grouped by
                               value, footprint and DNP), <board>_positions.csv
                               (pick and place, mm, both sides),
                               <board>_placement.pdf (placement drawing, top
                               and bottom), <board>_top_bottom_2D_3D.pdf (2D
                               copper and silk, 3D renders), <board>_ibom.html
                               (interactive BOM for hand assembly; False skips)
      fabrication/panel/gerber/  the panel's Gerbers and drill, User.Comments
                               included (the V-score lines), when a KiKit preset
                               kikit_panel.json is beside the board (or `panel`
                               gives one: a path or a preset dict; False skips;
                               stdio servers only: a preset can run Python)
      fabrication/fixture/     when the board has test points: <board>_test_points.csv
                               (net, position, side, access, nail size), <board>_test_coverage.csv
                               (nets per method), <board>_fixture_map.pdf (bed of
                               nails and flying probe drawings), <board>.d356
                               (IPC-D-356 netlist); False skips
      <board>_rev<N>_fabrication.zip  the whole fabrication/ tree, to send
    plus the schematic PDF and a BOM copy beside the board (schematics never go
    into fabrication/). The panel board itself goes to panel/.

    Before anything, DRC with schematic parity: errors, unrouted connections
    and parity errors stop it (`blocked`, with the list) unless
    `allow_drc_errors`. A violation you have decided to live with is recorded
    once with accept_drc_violations and no longer blocks. A board open in
    KiCad with unsaved changes is refused: files are made from the saved board.

    `revision` overrides the board's title-block revision in the zip
    name (default 1). `fab_house` "jlcpcb" or "pcbway" adds that house's own
    BOM and CPL to assembly/ (part numbers from LCSC / MPN fields;
    `rotation_offsets` {"SOT-23*": 180} or a "JLCPCB Rotation Offset" field
    corrects rotations). `step`, `ipc2581`, `odb` add fabrication/mechanical/.
    `fixture` takes the fixture maker's limits in mm, named as in
    place_bottom_test_points: {"pitch_mm": 1.91, "edge_mm": 5, ...}.
    `variant` builds one design variant. Generated folders are replaced.
    """
    unsaved = _unsaved_changes(board)
    if unsaved:
        raise ToolInputError(
            f"{Path(board).name} has unsaved changes in KiCad: " + "; ".join(unsaved[:8]),
            remedy="Save the board in KiCad (Ctrl+S), then run this again: "
                   "production files are made from the saved file.")
    unchecked = unsaved is None and _board_lock(board) is not None
    result = fab.manufacturing_package(install(), board, output_dir, fab=fab_house, variant=variant,
                                     check_drc=check_drc, allow_drc_errors=allow_drc_errors,
                                     assembly=assembly, assembly_pdfs=assembly_pdfs,
                                     panel=panel, schematic_pdf=schematic_pdf, make_zip=make_zip,
                                     revision=revision, step=step, ipc2581=ipc2581, odb=odb,
                                     interactive_bom=interactive_bom, rotation_offsets=rotation_offsets,
                                     fixture=fixture)
    if unchecked and isinstance(result, dict):
        result["warning"] = UNREACHABLE_EDITOR
    return result


@mcp.tool(annotations=EDIT)
@tool_result
def accept_drc_violations(board: str, violation_type: str | None = None, item: str | None = None,
                          note: str = "", remove: bool = False) -> dict:
    """Record DRC violations you have decided to live with, so export_manufacturing's DRC check lets them through.

    Matches the board's current violations by `violation_type` (glob, e.g.
    "items_not_allowed") and/or `item` (glob on an item's description, e.g.
    "Footprint J7"). Each is stored by type and the ids of its items in
    <board>.kicad_mcp.json beside the board, so it stays accepted when parts
    move, and comes back if other items are involved. `note` says why.
    `remove` takes matching acceptances back. Exclusions made in KiCad's DRC
    dialog are honoured too, without this.
    """
    return fab.accept_violations(install(), board, violation_type, item, note=note, remove=remove)


@mcp.tool(annotations=READ)
@tool_result
def board_statistics(board: str) -> dict:
    """Board statistics as KiCad's Board Statistics dialog has them, via kicad-cli. Works with KiCad closed.

    Size, area, thickness, copper and component density per side, smallest
    track width, track gap and drill, pad counts by kind (SMD, through-hole,
    NPTH, castellated, press-fit), via counts by kind, component counts per
    side and mount, and every drill size with its count -- what a quote form asks.
    """
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
        result = fab.export_pcb(install(), board, "stats", Path(tmp) / "stats.json")
    if not result.get("stats"):
        return result
    return {"board": str(Path(board).resolve()), **result["stats"]}


# --- parts and prices ------------------------------------------------------


@mcp.tool(annotations=READ_WEB)
@tool_result
def search_parts(query: str, provider: str = "lcsc", package: str | None = None, basic_only: bool = False,
                 in_stock: bool = False, limit: int = 10) -> dict:
    """Find real parts to buy: stock, price breaks, datasheet, and for LCSC whether JLCPCB stocks it as a basic part.

    `query` is a value and package ("100nF 0402", "4k7 0603"), an MPN
    ("AMS1117-3.3"), or words ("LDO 3.3V SOT-23"). At LCSC, resistors and
    capacitors are matched by value and package (m is milli, M is mega: "3mΩ
    2512 1%"); parts of another value or MOSFET channel are left out, and
    `match` says "exact", "unverified" (the catalogue does not state it) or
    "differs" (`differs`: tolerance, voltage, package). An unknown MPN finds
    nothing. LCSC stock and price here are JLCPCB's assembly catalogue, a copy;
    get_part_offers gives the LCSC shop's own. `provider`: "lcsc" (LCSC/JLCPCB, no key
    needed; basic and preferred parts first -- no JLCPCB feeder fee), "octopart"
    (every authorised distributor, via Nexar), "mouser", "digikey", or "all"
    (every configured one; kicad_status says which are). `basic_only` keeps
    JLCPCB basic/preferred parts; `in_stock` drops parts with none in stock.
    Store a choice on the symbol with set_symbol_fields ({"LCSC": "C1525"} or
    {"MPN": ..., "Manufacturer": ...}); export_manufacturing reads those fields.
    """
    return parts.search(query, provider=provider, package=package, basic_only=basic_only,
                        in_stock=in_stock, limit=limit)


@mcp.tool(annotations=READ_WEB)
@tool_result
def get_part_offers(part_number: str | list[str], provider: str | None = None) -> dict:
    """Stock, price breaks, minimum order, specs, datasheet and lifecycle for one part number, or for a list.

    An LCSC number (C25804) is looked up at LCSC; an MPN at Octopart (every
    authorised seller's offer), Mouser and Digi-Key, whichever are configured,
    or `provider` names one. LCSC figures are its shop's; `jlcpcb_stock` is the
    separate stock of JLCPCB's assembly service. A list returns `results` in
    order, each as for a single number or with its own `error`, and `failed`.
    """
    if not isinstance(part_number, str):
        return parts.get_parts(part_number, provider)
    return parts.get_part(part_number, provider)


@mcp.tool(annotations=EDIT_WEB)
@tool_result
def import_lcsc_part(project: str, lcsc: str | list[str], library: str = "LCSC", model: bool = True,
                     overwrite: bool = False, place: dict | None = None) -> dict:
    """Import parts by LCSC number (C6186) into the project: schematic symbol, footprint and 3D model, ready to place.

    Converted from the JLCEDA/EasyEDA official library into the project's own
    libraries: <library>.kicad_sym, <library>.pretty and <library>.3dshapes
    (STEP), registered in the project's sym-lib-table and fp-lib-table. The
    symbol carries Footprint, Datasheet, LCSC, MPN, Manufacturer and the JLCPCB
    part class, so the BOM and export_manufacturing already have them. `lcsc`
    takes one number or a list. A part already in the library is kept unless
    `overwrite`. `place` {"schematic", "nets": {pin: net}, "x", "y",
    "reference"} also places the (single) imported symbol, as
    add_symbol_to_schematic does. Find numbers with search_parts. The source,
    "JLCEDA/EasyEDA official library (https://lceda.cn/, https://easyeda.com)",
    is written into each part and must be credited when you mention the part.
    """
    codes = [lcsc] if isinstance(lcsc, str) else list(lcsc)
    if not codes:
        raise ToolInputError("Give at least one LCSC number.")
    done, failed = [], {}
    for code in codes:
        try:
            done.append(lcsc_import.import_part(install(), project, code, library=library, model=model,
                                                overwrite=overwrite))
        except KicadMcpError as exc:
            failed[code] = exc.message
    _INDEX_CACHE.clear()
    _FP_INDEX_CACHE.clear()
    out = {"imported": done, "source": lcsc_import.SOURCE}
    if failed:
        out["failed"] = failed
    if place and done:
        if len(done) != 1:
            raise ToolInputError("place works with one imported part at a time.")
        with SCHEMATIC_EDIT_LOCK:  # the download above ran outside it; placing picks a reference
            out["placed"] = _place_imported(done[0], place)
    return out


def _place_imported(part: dict, place: dict):
    """Place an imported LCSC part on place["schematic"], then copy its LCSC fields onto it."""
    args = {"path": place["schematic"], "lib_id": part["symbol"],
            "assignments": place.get("nets") or {}, "footprint": part["footprint"],
            "library_fields": True}
    for key in ("x", "y", "reference", "value", "angle", "global_nets"):
        if key in place:
            args[key] = place[key]
    if "reference" not in place:
        prefix = re.sub(r"[^A-Za-z]", "", str(part.get("reference_prefix") or "U")) or "U"
        args["reference"] = SchematicEditor.load(place["schematic"]).next_reference(prefix)
    placed = add_symbol_to_schematic(**args)
    if isinstance(placed, dict) and placed.get("reference"):
        editor = SchematicEditor.load(place["schematic"])
        editor.set_fields(placed["reference"],
                          {k: v for k, v in part["fields"].items() if k not in ("Description",)})
        editor.save()
    return placed


def _bom_for_pricing(schematic: str, variant: str | None) -> tuple[list[dict], list[dict]]:
    design = fab.design_parts(install(), Path(schematic), variant)
    lines, left_out = fab.bom_lines(design, "generic")
    for line in lines:
        refs = set(line["references"])
        sample = next(p for p in design if p["reference"] in refs)
        line["lcsc"] = fab.field(sample, fab.PART_FIELDS["jlcpcb"])
        line["mpn"] = fab.field(sample, fab.PART_FIELDS["generic"][:2])
    return lines, left_out


@mcp.tool(annotations=READ_WEB)
@tool_result
def price_bom(schematic: str, boards: int = 1, provider: str = "auto", variant: str | None = None) -> dict:
    """Cost and availability of a design's BOM for `boards` boards, from its LCSC / MPN fields.

    Each line is priced at the quantity actually bought (boards x parts per
    board, raised to the minimum order) at its break price. A line with an
    LCSC field is priced at LCSC; one with an MPN field at Octopart, Mouser or
    Digi-Key (`provider` "auto" picks the cheapest that has the stock). Returns
    the total and per-board cost, each line's source, stock and price, lines
    short of stock, lines with no part number (assign_lcsc_parts or
    search_parts fill them), and how many are JLCPCB extended parts (each adds
    a feeder fee). DNP and not-in-BOM parts are left out.
    """
    if boards < 1:
        raise ToolInputError("boards is at least 1.")
    lines, left_out = _bom_for_pricing(schematic, variant)
    out = parts.price_bom(lines, boards=boards, provider=provider)
    out["left_out"] = left_out
    return out


@mcp.tool(annotations=EDIT_WEB)
@tool_result
def assign_lcsc_parts(schematic: str, references: list[str] | None = None, basic_only: bool = True,
                      apply: bool = False, overwrite: bool = False, variant: str | None = None) -> dict:
    """Pick an LCSC/JLCPCB part for each BOM line that has none, by value and footprint package.

    For every line without an LCSC field (or every line with `overwrite`;
    only `references` if given) it searches LCSC for the value plus the
    package read from the footprint (R_0603_1608Metric -> 0603, SOT-223...),
    preferring JLCPCB basic parts in stock (`basic_only`), and proposes the
    best. With `apply` it writes the LCSC field onto those symbols, on
    whichever sheet they are; check the proposals first without it.
    """
    from . import schematic as _sch  # noqa: PLC0415
    lines, _ = _bom_for_pricing(schematic, variant)
    proposals, skipped = [], []
    for line in lines:
        if references and not set(line["references"]) & set(references):
            continue
        if line["lcsc"] and not overwrite:
            continue
        fp = line["footprint"].split(":")[-1]
        pkg = parts._PKG.search(fp)
        package = pkg.group(1) if pkg else None
        if not package:
            m = re.search(r"(SOT-\d+(?:-\d+)?|SOIC-\d+|SOP-\d+|TSSOP-\d+|QFN-\d+|LQFP-\d+|TO-\d+|SOD-\d+|SMA|SMB|SMC|DFN-\d+|MSOP-\d+)", fp)
            package = m.group(1) if m else None
        value = line["value"]
        if parts.parse_passive(value) is None and not re.search(r"[A-Za-z]{2,}\d|\d[A-Za-z]{2,}", value):
            # "IN", "CONN": the value says nothing; the footprint name does.
            value = re.sub(r"[_]+", " ", fp)
            package = None
        query = f"{value} {package}" if package else value
        try:
            found = parts.lcsc_search(query, None, basic_only, True, 3)
            if not found and basic_only:
                found = parts.lcsc_search(query, None, False, True, 3)
        except Exception as exc:  # noqa: BLE001 - one line failing must not lose the others
            skipped.append({"references": line["references"], "why": str(exc)})
            continue
        if package:
            found = [f for f in found if package.lower() in f["package"].lower()] or found
        if not found:
            skipped.append({"references": line["references"], "why": f"nothing for {query!r}"})
            continue
        best = found[0]
        proposals.append({"references": line["references"], "value": line["value"], "footprint": fp,
                          "query": query, "lcsc": best["part_number"], "mpn": best["mpn"],
                          "package": best["package"], "jlcpcb_basic": best["jlcpcb_basic"],
                          "stock": best["stock"], "description": best["description"][:120],
                          **({"differs": best["differs"]} if best.get("differs") else {}),
                          "alternatives": [f["part_number"] for f in found[1:]]})
    written = []
    if apply and proposals:
        where = {}
        for sym, _names, file in _sch.hierarchy_symbols(schematic):
            where.setdefault(sym.reference, file)
        for prop in proposals:
            for ref in prop["references"]:
                file = where.get(ref)
                if file is None:
                    continue
                editor = SchematicEditor.load(file)
                try:
                    editor.set_fields(ref, {"LCSC": prop["lcsc"]})
                except ToolInputError:
                    continue
                editor.save()
                written.append(ref)
    return {"schematic": schematic, "proposals": proposals, "not_found": skipped,
            "applied": apply, "written": written}


# --- analysis ------------------------------------------------------------


@mcp.tool(annotations=READ)
@tool_result
def check_dfm(board: str, fab: str = "jlcpcb", overrides: dict | None = None) -> dict:
    """Can this fab make this board? Checks the saved board against the fab's standard capabilities.

    `fab` "jlcpcb" or "pcbway" (2-layer and multilayer limits). Measures the
    smallest track, via drill and diameter, annular rings and holes, the
    board size and layer count, then runs KiCad's DRC on a copy whose rules
    are the fab's minimums (clearance, hole clearance, hole to hole, copper to
    edge, silkscreen text), so only what the fab cannot make is reported:
    `problems` from the measures, `violations` from the DRC with where.
    `overrides` sets limits for an advanced process, e.g. {"track": 0.09,
    "clearance": 0.09, "via_drill": 0.2}. Run the normal run_drc too: this
    does not check design intent (net class rules, unconnected nets).
    """
    return analysis.check_dfm(install(), board, fab=fab, overrides=overrides)


@mcp.tool(annotations=READ)
@tool_result
def calculate_impedance(kind: str = "microstrip", width: float | None = None, target_ohm: float | None = None,
                        spacing: float | None = None, board: str | None = None, layer: str = "F.Cu",
                        height: float | None = None, er: float | None = None,
                        thickness: float | None = None) -> dict:
    """Trace impedance, or the width for a target impedance: single-ended or edge-coupled differential.

    With `board` and `layer` the geometry comes from the board's stackup
    (height to the nearest plane, εr, copper thickness; microstrip on outer
    layers, stripline between planes); otherwise give `kind`
    ("microstrip"/"stripline"), `height` (dielectric, or plane-to-plane for
    stripline) mm, `er` and `thickness` mm. `width` gives Z0 (and Zdiff with
    `spacing`); `target_ohm` gives the width that reaches it (differential
    when `spacing` is given: 90 Ω USB, 100 Ω Ethernet/LVDS). Closed-form
    formulas (Hammerstad-Jensen, IPC-2141): within a few percent; ask the
    fab's calculator for controlled-impedance orders.
    """
    geo = {"kind": kind, "height_mm": height, "er": er or 4.3, "thickness_mm": thickness or 0.035}
    if board:
        geo = {**analysis.layer_geometry(board, layer), **{k: v for k, v in (("height_mm", height), ("er", er),
                                                                            ("thickness_mm", thickness)) if v}}
    if not geo.get("height_mm"):
        raise ToolInputError("Give board and layer, or height (mm).")
    out = {"geometry": geo}
    if target_ohm is not None:
        w = analysis.width_for(geo["kind"], target_ohm, geo["height_mm"], geo["er"], geo["thickness_mm"], spacing)
        if w is None:
            raise ToolInputError(f"No width between 0.01 and 20 mm gives {target_ohm} Ω here.",
                                 remedy="Change the spacing, or the layer / dielectric height.")
        out["width_mm"] = w
        width = w
    if width is None:
        raise ToolInputError("Give width (to get the impedance) or target_ohm (to get the width).")
    out.update(analysis.impedance(geo["kind"], width, geo["height_mm"], geo["er"], geo["thickness_mm"], spacing))
    if spacing is not None:
        out["spacing_mm"] = spacing
    return out


@mcp.tool(annotations=READ)
@tool_result
def trace_current(current: float | None = None, width: float | None = None, temp_rise: float = 10.0,
                  copper_oz: float = 1.0, internal: bool = False, length_mm: float | None = None) -> dict:
    """IPC-2221 trace sizing: the width for `current` amps, or the current a `width` mm trace carries.

    `temp_rise` °C above ambient, `copper_oz` (1 oz = 35 µm), `internal` for
    inner layers (half the capacity). With `length_mm` also the resistance,
    and for a current the voltage drop and heat.
    """
    return analysis.current_width(current, width, temp_rise, copper_oz, internal, length_mm)


@mcp.tool(annotations=READ)
@tool_result
def net_lengths(board: str, nets: list[str] | None = None, current: float | None = None,
                copper_oz: float | None = None) -> dict:
    """Routed length, vias, layers, narrowest width and resistance per net, with diff-pair skew.

    Reads the saved board. `nets` limits it ("/USB_D+", "USB_D+" both match).
    Pairs named X_P/X_N, X+/X-, XP/XN are matched and their length difference
    reported. With `current` amps, the worst-case voltage drop along each net
    (every segment in series).
    """
    return analysis.net_lengths(board, nets, current, copper_oz)


@mcp.tool(annotations=READ)
@tool_result
def simulate_spice(schematic: str, analysis_command: str | None = None, probes: list[str] | None = None,
                   points: int = 50, timeout: int = 300,
                   corners: dict[str, list | float | str] | list[dict] | None = None,
                   limits: dict[str, dict] | None = None, run_control: bool = True) -> dict:
    """Simulate a schematic or a SPICE netlist file in ngspice: operating point, transient, AC, DC sweep, corners.

    `schematic` is a .kicad_sch or a netlist (.cir, .ckt, .sp, .spice). A schematic's netlist comes from kicad-cli, with each symbol's Sim.* fields (Device:R
    and friends simulate as they are; sources from the Simulation_SPICE
    library, e.g. VDC with Sim.Params "dc=5 ac=1", VSIN, VPULSE).
    `analysis_command` is a SPICE line: ".op", ".tran 1u 10m",
    ".ac dec 20 10 1Meg", ".dc V1 0 5 0.1"; without it the analysis in the
    schematic's own text is used. `probes` are vectors: node names ("/OUT",
    "v(/OUT)"), currents ("i(V1)"), or vdb/vp(node) for AC; default every
    node. Returns node voltages for .op, else per probe min/max/initial/final
    and `points` samples of the curve. A .control block in the schematic's
    text or in the netlist runs first, over stdio or with --trust-project-code
    (returned as `schematic_control`, with a netlist's `control_output`);
    elsewhere it is dropped (`schematic_control_ignored`). `run_control` False
    leaves it out: do so for a netlist whose block loops or quits.

    `corners` runs the circuit once per set of values: {"l": ["0.75u",
    "1.1u"], "cout": ["80u", "160u"]} is every combination, a list of
    {"l": ..., "cout": ...} those sets (up to 200). Names are .param names, or
    R, C and L of the main circuit; numbers as SPICE reads them (m is milli,
    meg mega). `limits` judges measurements in every run: {"vmax": {"measure":
    "max v(out) from=1u", "max": 5.25}, "vmin": {..., "min": 4.75}}. `measure`
    is ngspice's meas without analysis and name (after .op a vector, "v(out)");
    without it, the value the netlist's own .meas or echo prints as `name =`.
    Returns pass, fail or "not measured" per corner and overall, and per
    measurement its `worst` corner with the margin and its `range`. With
    limits and no `probes`, corners return measurements only.
    """
    is_netlist = Path(schematic).suffix.lower() in analysis.NETLISTS
    return analysis.simulate(None if is_netlist else install(), schematic, analysis_command, probes, points, timeout,
                             corners, limits, run_control)


# --- board photography ---------------------------------------------------------------


@mcp.tool(annotations=READ)
@tool_result
def board_scan_guide(camera_source: str = "pwa") -> dict:
    """How to photograph a board live from a phone: what to install on the computer and the phone, the stream
    settings, how to light and frame the board for the sharpest, most readable pictures, and the order of the
    tools (`steps`). Show it to the operator before start_board_scan."""
    from . import board_scan  # noqa: PLC0415
    if camera_source not in ("rtmp", "pwa"):
        raise ToolInputError("camera_source must be rtmp or pwa.")
    setup = board_scan.pwa_guide() if camera_source == "pwa" else board_scan.guide()
    return {**setup, "ffmpeg": board_scan.find_ffmpeg(),
            "steps": ["start_board_scan (the operator opens its link or scans the QR code)",
                      "board_scan_status (until streaming)",
                      "capture_board_face of the whole face (light_sweep_s to show the tracks)",
                      "review_board_face (accept, with scale)",
                      "tell the operator to hold the phone close, then guide_board_face (short wait_s, call again)",
                      "combine_board_photos(sources=files, output=..., onto=reference, detail=2)",
                      "the other face the same way", "stop_board_scan"]}


@mcp.tool(annotations=ADD_WEB)
@tool_result
def start_board_scan(output_dir: str, local_address: str | None = None, port: int = 1935,
                     duration_s: float = 1800, camera_source: str = "pwa",
                     whip_endpoint: str | None = None, rtsp_port: int = 8554):
    """Photograph a board live from a phone (local sessions only).

    camera_source="pwa" (default): the PWA Camera web page. Opens a temporary HTTPS address to this
    computer (install_phone_relay once, and the internet). The phone may be on another network or on
    mobile data: the video then comes through a tunnel (srv.us or localhost.run), else straight over the LAN. Show
    the operator the QR code in the result. Own MediaMTX: its HTTPS `whip_endpoint` ending in
    /pcb/whip, loopback RTSP on `rtsp_port`.
    camera_source="rtmp": an app (AnyCamera, Larix) publishes to the returned `destination`; FFmpeg
    listens on `local_address` (default: the LAN address) and `port`. Unencrypted: trusted network only.
    Pictures go to a new board-scan-<time> folder in `output_dir`. Returns at once, listening; `setup`
    says what to install and how. Ends after `duration_s` or stop_board_scan. Changes no design.
    Then, once streaming, for each face: capture_board_face of the whole face, review_board_face,
    guide_board_face for close-ups, combine_board_photos. If the phone disconnects, the scan stays alive:
    the operator opens the same link again.
    """
    from . import board_scan  # noqa: PLC0415
    out = board_scan.start(output_dir, local_address, port, duration_s, camera_source, whip_endpoint, rtsp_port)
    return [out, Image(path=out["qr_code"])] if "qr_code" in out else out


@mcp.tool(annotations=READ)
@tool_result
def board_scan_status(session_id: str, preview: bool = False):
    """State of a board scan (listening, streaming, stale, stopped, error), decoded dimensions, frame age,
    sample rate, dropped frames (short of 5 a second since the phone connected), the last error and the
    decoder's last messages. `preview` adds a reduced JPEG of the newest frame, to check framing and
    light before capturing."""
    from . import board_scan  # noqa: PLC0415
    out = board_scan.status(session_id)
    shot = board_scan.preview(session_id) if preview else None
    return [out, Image(data=shot[0], format="jpeg")] if shot else out


@mcp.tool(annotations=ADD)
@tool_result
def capture_board_face(session_id: str, face: str, light_sweep_s: float | None = None):
    """Capture one face ("front" or "back"): a fresh burst of 5 frames (3 when a 4K stream is slow), the
    sharpest kept at full resolution as a candidate, with its score, the burst's scores, warnings
    (clipped_highlights, dark, motion) and a reduced preview. To make the tracks stand out, pass
    `light_sweep_s` (5 to 40): for that long the operator moves a low lamp once round the board, phone and
    board still, and the frames become one picture lit best everywhere; tell them before calling. Nothing
    is saved until review_board_face accepts it; a new capture replaces the previous candidate.
    Take the whole face with it; for close-ups of an accepted face use guide_board_face."""
    from . import board_scan  # noqa: PLC0415
    out, jpeg = board_scan.capture_with_preview(session_id, face, light_sweep_s)
    return [out, Image(data=jpeg, format="jpeg")]


@mcp.tool(annotations=ADD)
@tool_result
def review_board_face(session_id: str, candidate_id: str, accept: bool,
                      scale_points: list[list[float]] | None = None, length_mm: float | None = None,
                      landmarks: dict[str, list[float]] | None = None) -> dict:
    """Accept or discard a captured candidate. Accepted, it becomes <face>-NNN.png (earlier pictures are
    kept) and the face's active revision in manifest.json. `scale_points` [[x, y], [x, y]] are two points
    in full-resolution pixels a known `length_mm` apart on the board plane (a ruler's ends): they give
    mm_per_px. `landmarks` {name: [x, y]} are points visible on both faces (mounting holes, through-hole
    pins), with the same name on each, to line the faces up later. Scale and landmarks are kept in the
    manifest; a wrong value leaves the candidate to review again. Accept only when the smallest
    markings are readable: a score only ranks a burst. With the whole face accepted, guide_board_face
    takes its close-ups."""
    from . import board_scan  # noqa: PLC0415
    return board_scan.review(session_id, candidate_id, accept, scale_points, length_mm, landmarks)


@tool_result
def _start_board_guide(session_id: str, face: str, columns: int | None, rows: int | None, source: str | None,
                       corners: list[list[float]] | None, tiles: list[int] | None) -> dict:
    from . import board_scan  # noqa: PLC0415
    board_scan.start_guide(session_id, face, columns, rows, source, corners, tiles)
    return {}


@tool_result
def _board_guide_report(session_id: str):
    from . import board_scan  # noqa: PLC0415
    out, pictures = board_scan.guide_report(session_id)
    return [out, *(Image(data=p, format="jpeg") for p in pictures)]


@mcp.tool(annotations=ADD)
async def guide_board_face(session_id: str, face: str, columns: int | None = None, rows: int | None = None,
                           source: str | None = None, corners: list[list[float]] | None = None,
                           tiles: list[int] | None = None, wait_s: float = 90, ctx: Context | None = None):
    """Grab close-ups of one face all the while the phone moves over it, and lead the operator to what is left.

    Use this instead of capture_board_face for tracks and markings close up, after the whole face is
    captured and accepted: nothing waits for a review, every close, sharp view of board not yet covered is saved
    as it comes (no chat turn per shot), squares advance by themselves, and the close-ups are read afterwards,
    all together. PWA Camera's screen says which way to go and shows what is covered (other sources are grabbed
    too, without the screen).
    BEFORE calling, tell the operator to hold the phone close (about 8 cm on a 41 x 63 mm board) and move it over
    the board. Pass a short `wait_s` (about 20) and call again with only session_id and face until `finished`: a
    long wait leaves you unable to answer an operator who talks while on the phone. If the phone disconnects,
    the scan and its close-ups stay: the operator opens the same link again.
    Coverage is counted on numbered squares of the whole-face picture: the newest accepted one of `face` showing
    the whole board, or `source` (with `corners`, the board's four corners in its pixels, when they are not
    certain); with neither, the guide first takes it itself. The grid has 4 squares along the short side (4
    columns x 6 rows on a 41 x 63 mm board); `columns` and `rows` override it (larger squares accept shots from
    further away), `tiles` covers only those squares again. Waits up to `wait_s` (0 returns at once), reporting
    progress. Pictures go to guided/ in the scan's folder and manifest.json; the result has the files, the
    board's map and one sheet of all of them. Then combine_board_photos(sources=files, output=...,
    onto=reference, detail=2)."""
    started = _start_board_guide(session_id, face, columns, rows, source, corners, tiles)
    if "error" in started:
        return started
    from . import board_scan  # noqa: PLC0415
    end = time.monotonic() + max(0.0, min(float(wait_s), 600.0))
    reported = None
    while time.monotonic() < end:
        try:
            state = board_scan.guide_state(session_id)
        except KicadMcpError:
            break
        if not state["active"] or state["step"] == "finished" or state["stream"] in ("stopped", "error"):
            break
        done = len(state["done"]) + len(state["skipped"])
        if ctx and (done, state["step"], state["shots"]) != reported:
            reported = (done, state["step"], state["shots"])
            # progress must grow with every report: the close-ups count between two squares
            await ctx.report_progress(done + min(state["shots"], 999) / 1000, state["total"] or None,
                                      "taking the whole face" if state["step"] == "whole"
                                      else f"{state['shots']} close-ups, square {state['target']} next")
        await asyncio.sleep(0.5)
    return _board_guide_report(session_id)


@mcp.tool(annotations=OUTPUT)
@tool_result
def stop_board_scan(session_id: str) -> dict:
    """Stop a board scan: end FFmpeg, release the port, drop unreviewed candidates. Returns the manifest,
    the accepted face pictures, the landmarks named on both, and the faces still missing or without a
    scale. Safe to call twice."""
    from . import board_scan  # noqa: PLC0415
    return board_scan.stop(session_id)


# --- board model: reverse engineering a board without documentation ------------------


@mcp.tool(annotations=OUTPUT)
@tool_result
def combine_board_photos(sources: list[str], output: str, overwrite: bool = False, onto: str | None = None,
                         detail: int = 1) -> list[dict | Image]:
    """Make one picture of a board face from several taken with the light in different places.

    `sources` lists the pictures, or one folder of them (60 at most are used, spread over the folder): phone
    and board still, a low lamp moved round. Each is laid on the sharpest, and every part of the board comes
    from the pictures where its detail stands out best and nothing is burnt out. `output` is the .png to
    write. `left_out` lists pictures that do not match. With `onto`, a picture of the whole face, `sources` may
    be close-ups of its pieces and pictures tilted up to 30 degrees (they show the board beside tall parts);
    `detail` 2 to 4 enlarges the result to hold what the close-ups show. After guide_board_face: `sources` its
    files, `onto` its reference, `detail` 2. The pictures are laid on the plane of the board, so tall parts
    (electrolytics, crystals, connectors) can come out doubled: read those on the close-ups themselves.
    Then prepare_board_photos. While a phone streams, capture_board_face with light_sweep_s does it at once.
    """
    from . import board_light  # noqa: PLC0415
    out, picture = board_light.combine(sources, output, overwrite, onto, detail)
    return [out, Image(data=picture, format="jpeg")]


@mcp.tool(annotations=EDIT)
@tool_result
def prepare_board_photos(sources: list[str], output_dir: str | None = None, board_size_mm: list[float] | None = None,
                         scale_points: dict | None = None, length_mm: float | None = None,
                         corners: dict | None = None, landmarks: dict | None = None, path: str | None = None,
                         force: bool = False, overwrite: bool = False) -> dict | list[dict | Image]:
    """Make photos of a real board ready to be read: square, to scale, lined up and cut into tiles.

    `sources`: [front, back] pictures, [front] alone, or the folder of a board scan, which brings its scale
    and landmarks. The scale comes from `board_size_mm` [width, height] as the front photo shows the board,
    or from two `scale_points` {"front": [[x, y], [x, y]]} (or "back") that are `length_mm` apart. The
    board's corners are found; when they are not certain, the photo comes back with `needs_corners`: call
    again with `corners` {"front": [[x, y] x 4]}. `landmarks` {"front": {"hole": [x, y]}, "back": {...}}
    line the faces up; without them the back is assumed turned over left to right. All in photo pixels.

    A blurred, burnt-out, tilted or too small photo is refused with the reason (`rejected`) unless `force`.
    Writes front.png, back.png, back-through-front.png (the back seen through the front, to follow tracks
    across vias) and tiles/ in `output_dir` (default prepared/ beside the photo; must be empty unless
    `overwrite`). Each tile says where it is in mm; with `path`, a board model, every part with a
    position also gets its own. Then read the tiles as `needs_reading` says and save what you see with
    update_board_model. Look at the pictures returned first: is the whole board there, square?
    """
    from . import board_photos  # noqa: PLC0415
    out, pictures = board_photos.prepare(sources, output_dir, board_size_mm, scale_points, length_mm, corners,
                                         landmarks, path, force, overwrite)
    return [out, *(Image(data=p, format="jpeg") for p in pictures)]


@mcp.tool(annotations=READ)
@tool_result
def view_board_photo(source: str, face: str, box_mm: list[float], look: str = "contrast") -> list[dict | Image]:
    """Look closely at a prepared photo of a real board: a piece enlarged, with more contrast and a grid in mm.

    `source` is the output folder of prepare_board_photos, `face` front or back, `box_mm` [x0, y0, x1, y1]
    on that face's own picture; 10 to 18 mm across shows single tracks. Read tracks and pins off the grid
    to write the routes of propose_connections_from_photo. `look` is a filter: contrast, relief (fine detail
    only, for lamp light), gaps (the lines beside tracks) or colour (small differences of colour, enlarged).
    """
    from . import board_tracks  # noqa: PLC0415
    out, picture = board_tracks.view(source, face, box_mm, look)
    return [out, Image(data=picture, format="jpeg")]


@mcp.tool(annotations=EDIT)
@tool_result
def next_board_step(source: str, path: str, answer: dict | None = None) -> list[dict | Image]:
    """Go from photos of a real board to its schematic and board, led by this server. Use it first, and until it says `draw`.

    `source` is the output folder of prepare_board_photos, `path` the board model (.json, made when missing).
    Call it, do what `do` says (read one picture, or pass `tell_the_operator` to the person at the board), and
    call it again with `answer` shaped as shown. It lays each part's pads on the photo and lists in
    `check_again` what does not match, follows the tracks by itself, supposes those that vanish under a part to
    go straight on, asks for closer, tilted or lamp-lit photos when these are not enough, then only about vias
    it cannot settle, pin names and pairs to measure. Look at nothing it does not ask for.
    """
    from . import board_cycle  # noqa: PLC0415
    out, picture = board_cycle.advance(footprint_index(None), source, path, answer)
    return [out, Image(data=picture, format="jpeg")] if picture else [out]


@mcp.tool(annotations=ADD)
@tool_result
def generate_board_from_model(path: str, schematic: str) -> dict:
    """Draw the board of the model at `path` beside the `schematic` generate_schematic_from_model made of it.

    The outline, every part where the photos show it (KiCad's footprint of its package, or the pads seen) and
    the tracks and vias followed on the photos. What nobody could follow stays unrouted (run_drc lists it).
    Fills the schematic's Footprint fields. A record of a real board, not one to manufacture.
    """
    from . import model_board  # noqa: PLC0415
    out = model_board.generate(install(), path, schematic)
    _FP_INDEX_CACHE.clear()
    return out


@mcp.tool(annotations=EDIT)
@tool_result
def trace_board_tracks(source: str, face: str = "back", path: str | None = None,
                      pins: list[dict] | None = None) -> list[dict | Image]:
    """Find a board face's tracks by itself: which vias and pins each joins, in one call. Try it first.

    For the face without parts, usually the back; on one crowded with parts it finds little that is true:
    there follow single tracks with propose_connections_from_photo. `source` is the output folder of
    prepare_board_photos. `pins` names pins as rows of evenly spaced ones: [{"ref": "J1", "pins": ["1", "3",
    "5"], "from": [x, y], "to": [x, y]}], where the first and last are, in mm on that face's picture; for a pin
    under a blob of solder give a row of its own, where the track leaves the solder.

    Returns `nets`, longest first, each with its pins, vias (`vias_front_mm`: where they come out on the
    front; `vias_on_both_mm`: those the other face shows too, a missing one may only be hidden), length and
    confidence, and a picture with the nets numbered: check it for tracks joined to the one beside. With `path`, a board model, nets joining named pins are saved as hypotheses; measured
    connections are never changed (`kept_measured`).
    """
    from . import board_nets  # noqa: PLC0415
    out, picture = board_nets.find(source, face, path, pins)
    return [out, Image(data=picture, format="jpeg")]


@mcp.tool(annotations=EDIT)
@tool_result
def propose_connections_from_photo(source: str, path: str, routes: list[dict]) -> dict:
    """Check tracks you followed by eye on the photos of a real board; save those that hold as hypotheses.

    You read the route, this checks it. `source` is the output folder of prepare_board_photos, `path` the
    board model, `routes` a list of {"a": "U1.7", "b": "J1.3", "legs": [{"face": "front", "points":
    [[x, y], ...]}]}: points in mm on that face's own picture (view_board_photo), one at every bend, within
    0.2 mm of the track. Start and end where the track leaves the pad. After a via go on with a leg on the
    other face, from the same via.

    A route is `followed` when the copper goes on all along it; otherwise it is not saved and `at_mm` says
    where it is `interrupted` (cut, under a part, or slipped onto the next track), `hidden` by print or
    glare, `unreadable`, or has `no_via` on both faces: look there again, and do not force it. It checks the
    copper, not that the ends are the pins you name. Measured connections are never changed (`kept_measured`).
    Boards recorded with more than two layers are refused.
    """
    from . import board_tracks  # noqa: PLC0415
    return board_tracks.propose(source, path, routes)


@mcp.tool(annotations=EDIT)
@tool_result
def update_board_model(path: str, changes: dict | None = None, remove: list[str] | None = None) -> dict:
    """Record what is known of a real board without documentation in its model, a .json file (made when missing).

    `changes` holds any of board, parts, pins, connections and notes. Parts merge by `ref`, pins by `ref`
    and `pin`, connections by their two ends; only the fields given change. A connection is {a, b, source}
    with ends REF.PIN (U1.7; J1.1.3 for a connector's row 1, column 3): source `continuity` (a multimeter
    reading) is a confirmed fact, `photo` a hypothesis with a `confidence` 0 to 1 and `evidence`. A photo
    cannot confirm a connection nor replace a measured one (listed in `kept_measured`). `remove` drops
    parts ("U2"), pins ("U2.5"), with their connections, or connections ("U1.7 - J1.1.3").

    The result is checked first: with errors nothing is written, and they are returned with the `shape`
    of a model. Call it with no changes on a new file for an empty model. Changes no schematic or board.
    """
    from . import board_model  # noqa: PLC0415
    return board_model.update(path, changes, remove)


@mcp.tool(annotations=EDIT)
@tool_result
def import_continuity_table(source: str, path: str, connector: str | None = None) -> dict:
    """Read a multimeter's continuity table (`source`, .md or .csv) into the board model at `path`.

    Columns: Position and Connected to, optionally Rest voltage and Notes (Italian headers are read too).
    A position is REF.PIN (J1.1.3 for row 1, column 3); a bare 1.3 or R1-C3 belongs to the part the
    markdown heading above the table names, by designator or by a size only one connector has (2x10,
    20 pin), or else to `connector`. "Connected to" holds pins (U1.7, U2 pin 3), a net
    name (GND, +3.3V), or NC for a pin measured as open; separate several with commas. Its parts must be
    in the model already (update_board_model).

    Measurements are confirmed facts and win over photo guesses. `conflicts` lists what disagreed: a
    position given twice with different targets (not applied), a photo guess that was dropped because the
    pin is open or on another named net, an earlier measurement that was kept, a changed net name. `unresolved` lists the rows that could not be used and
    why. Show both to the user. `not_measured` lists the rows still empty. If the measurements join two net names, nothing is written.
    """
    from . import continuity  # noqa: PLC0415
    return continuity.import_table(source, path, connector)


@mcp.tool(annotations=READ)
@tool_result
def check_board_model(path: str) -> dict:
    """Check a board model (update_board_model): errors such as unknown parts, pins listed twice or
    measurements joining two net names; warnings such as a net name no connection supports. Also its
    nets, each confirmed or still a hypothesis, the parts without a confirmed part number, and
    `to_measure`: the guessed connections to check with a multimeter, least certain first."""
    from . import board_model  # noqa: PLC0415
    return board_model.check_file(path)


@mcp.tool(annotations=EDIT)
@tool_result
def generate_schematic_from_model(path: str, output_dir: str | None = None, project_name: str | None = None,
                                  group_by_function: bool = True, overwrite: bool = False) -> dict:
    """Draw the board model at `path` (update_board_model) as a new KiCad project. Works with KiCad closed.

    Parts are boxes with the pins the model knows, joined by net labels, framed by their `function`
    (CAN, Power...) unless `group_by_function` is false. Guesses stay visible: a net that a photo guess
    helped to make is named with a final "?", the pins only guessed carry it in orange, and a part without
    a confirmed number has a "?" value and an orange Verify field.

    Returns `unconfirmed_connections`, `unconfirmed_parts`, `unmeasured_pins`, `not_drawn` (guesses that
    would short two named nets) and `joined_by_name_only`: tell the user how much is still a guess.
    `aligned` says KiCad's netlist matches the model; `erc` is KiCad's check. The project goes to
    `output_dir` (default <name>_kicad beside the model), which must be empty unless `overwrite`: that
    replaces the schematic, edits made in KiCad included. The report is also board_report.json there.
    """
    from . import model_schematic  # noqa: PLC0415
    return model_schematic.generate(install(), path, output_dir, project_name, group_by_function, overwrite)


# --- projects ------------------------------------------------------------


@mcp.tool(annotations=READ)
@tool_result
def list_project_templates() -> dict:
    """KiCad's project templates (Arduino shields, Raspberry Pi HATs, Eurocard, BeagleBone capes, STM32 boards...), for create_project."""
    return {"templates": project.list_templates(install())}


@mcp.tool(annotations=EDIT)
@schematic_edit
@tool_result
def create_project(directory: str, name: str, template: str | None = None, title: str = "",
                   company: str = "", revision: str = "", paper: str = "A4", copper_layers: int = 2,
                   board_size: dict | None = None, overwrite: bool = False) -> dict:
    """Start a new KiCad project: <name>.kicad_pro, the root schematic <name>.kicad_sch and the board <name>.kicad_pcb, in `directory`.

    `template` starts from one of KiCad's templates (list_project_templates):
    its board outline, mounting holes and connectors come along, renamed to
    the project. Otherwise blank, with `copper_layers` (2, 4, 6...) and, with
    `board_size` {"width", "height", "x", "y", "corner_radius"} mm, a
    rectangular outline. `title`, `company`, `revision` fill both title
    blocks. Then: draw_circuit, add_hierarchical_sheet,
    update_board_from_schematic, place_footprints, route_board, export_manufacturing.
    """
    out = project.create_project(install(), directory, name, template=template, title=title, company=company,
                                 revision=revision, paper=paper, copper_layers=copper_layers,
                                 board_size=board_size, overwrite=overwrite)
    _INDEX_CACHE.clear()
    _FP_INDEX_CACHE.clear()
    return out


@mcp.tool(annotations=ADD)
@schematic_edit
@tool_result
def add_hierarchical_sheet(parent: str, name: str, file: str | None = None, x: float = 50.8,
                           y: float = 50.8, width: float = 30.48, height: float | None = None,
                           pins: list[dict] | None = None, connect: bool = True) -> dict:
    """Add a hierarchical sheet to a schematic: the sheet symbol on `parent`, and its own .kicad_sch.

    `file` defaults to the name in lower case (power.kicad_sch), made blank
    when missing, with a hierarchical label per pin. `pins` [{"name",
    "direction" (input, output, bidirectional, tri_state, passive), "net"}]
    become sheet pins down the left side; with `connect` each gets a short
    wire and a label of its "net" (default its name) on the parent, so the
    sheet is joined in at once. Symbols placed on the new sheet are annotated
    under it. Reusing the same file for a second sheet makes a multi-instance
    sheet (each use its own parts on the board).
    """
    return project.add_sheet(install(), parent, name, file=file, x=x, y=y, width=width, height=height,
                             pins=pins, connect=connect)


@mcp.tool(annotations=EDIT)
@schematic_edit
@tool_result
def annotate_schematic(root: str, reset: bool = False, start: int = 1, dry_run: bool = False) -> dict:
    """Annotate a whole project from its root schematic: R? becomes R1, U? U3, on every sheet.

    Numbers continue after the highest used for each prefix, sheet by sheet
    as KiCad walks them, top to bottom then left to right. `reset` renumbers
    every symbol from `start` (power symbols kept). `dry_run` shows the
    changes without writing. A schematic open in KiCad must be reloaded after.
    """
    return project.annotate(root, reset=reset, start=start, dry_run=dry_run)


# --- import --------------------------------------------------------------


@mcp.tool(annotations=EDIT)
@tool_result
def import_altium(sources: list[str] | str, output_dir: str | None = None,
                  project_name: str | None = None, overwrite: bool = False) -> dict:
    """Convert Altium Designer files into a KiCad project whose schematic and board are already linked. Works with KiCad closed.

    `sources` is a folder or a list of .SchDoc / .PcbDoc files; a .PrjPcb is
    optional (loose sheets and a board are enough). Production panels with
    EmbeddedBoards references are skipped and described in production_panels.
    Designators are never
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


@mcp.tool(annotations=OUTPUT)
@tool_result
def interactive_bom(board: str, output: str | None = None, variant: str | None = None) -> dict:
    """Write an interactive HTML BOM of a board for hand assembly: one self-contained page. Works with KiCad closed.

    Front and back of the board are drawn from the .kicad_pcb (outline, pads,
    courtyards); the BOM lines come from the schematic (grouped like the
    manufacturing BOM, DNP parts listed apart), else from the footprints.
    Clicking a line lights its parts, clicking a part selects its line, arrow
    keys walk the list and Space ticks a line as placed (kept in the browser).
    Default output: fabrication/assembly/<board>_ibom.html, which
    export_manufacturing also writes.
    """
    return ibom.interactive_bom(install(), board, output, variant=variant)


@mcp.tool(annotations=OUTPUT)
@tool_result
def diff_revisions(new: str, old: str, output_dir: str | None = None, visual: bool = True) -> dict:
    """Compare two revisions of a design: what changed, structurally and on the drawing. Works with KiCad closed.

    `new` is a .kicad_pcb, .kicad_sch, .kicad_pro or project folder (a
    project compares both board and schematic). `old` is the same kind of
    file or folder, or a git revision of `new`'s repository: HEAD, HEAD~3, a
    tag or a commit (the project folder at that revision is used whole, so a
    hierarchy compares correctly).

    Schematic: components added, removed, revalued or with other fields;
    nets added, removed, renamed; pins moved to another net. Board:
    footprints added, removed, renumbered, moved or rotated or flipped,
    revalued, given another footprint; nets added or removed; per net routed
    length and vias that changed; totals (layers, size, tracks, vias, zones).
    With `visual`, both versions are plotted on the same page and overlaid
    (removed red, added green, unchanged grey) per board side, inner layer
    and schematic sheet, with the changed areas in mm. Output (default
    revision_diff/ beside `new`): diff.html, diff.json and the PNGs.
    """
    return revdiff.diff_revisions(install(), new, old, output_dir, visual=visual)


@mcp.tool(annotations=EDIT)
@tool_result
def import_orcad(source: str, output_dir: str | None = None, project_name: str | None = None,
                 overwrite: bool = False, board: str | bool | None = None, schematic: str | None = None) -> dict:
    """Convert an OrCAD Capture design (.DSN) and its OrCAD Layout board (.MAX) into a KiCad project, checked net by net. Works with KiCad closed.

    `source` is the .DSN (or the folder holding it). Every page becomes a sheet
    under a root sheet; symbols go into the project library <name>.kicad_sym
    (multi-unit packages as KiCad units, Capture's invisible power pins as
    hidden power pins); globals become power symbols, ports and off-page
    connectors global labels, net aliases labels, and hierarchical blocks
    sheets of their own. Capture stores which wire
    each pin sits on and which net each wire belongs to; KiCad's own netlist
    of the result is compared with that, pin by pin.

    A .DSN can hold several schematics (one per board of a product, or old
    revisions): `schematic` names the one to convert. By default it is the
    one whose parts the board has, or without a board the design's root one;
    `schematics_in_file` lists them all.

    The board: `board` is the Layout .MAX; by default the one beside the .DSN
    with the same name (backups ignored) is used, and board=False skips it.
    Every part is placed as Layout has it, with its own pads (shapes, sizes,
    drills, mask openings from its padstacks), silkscreen, assembly drawing
    and place outline (as courtyard); tracks, vias (free vias included),
    copper areas and pours (filled), the outline and the free drawing follow,
    and the project gets Layout's spacing rule. Its footprints go into the
    project library <name>.pretty, and the schematic's Footprint fields point
    there. Pads take their nets from the schematic, so board and schematic
    agree by construction; the report lists where Layout's own nets disagree,
    KiCad's schematic parity and DRC. Parts only on the board (mounting
    holes, a display) are board-only footprints.

    Without a board, footprints are mapped from the Layout names (SM/R_0603,
    SOG.050/8/..., CPCYL1/...) to KiCad's libraries where a rule knows them;
    the OrCAD name stays in the OrCAD_Footprint field and the unmapped ones
    are listed. `aligned` is true only when every page was read and every net matches (and, with a
    board, parity is clean). The project goes to `output_dir` (default
    `<name>_kicad` beside the .DSN), which must be empty unless `overwrite`.
    The full report is `import_report.json` there.
    """
    return _orcad_importer.convert(install(), source, output_dir=output_dir, project_name=project_name,
                                   overwrite=overwrite, board=board, schematic=schematic)


@mcp.tool(annotations=EDIT)
@tool_result
def import_eagle(source: str, output_dir: str | None = None, project_name: str | None = None,
                 overwrite: bool = False, mode: str = "auto", project: str | None = None,
                 board: str | bool | None = None) -> dict:
    """Convert an Eagle schematic (.sch, any version from 3) and its board into one linked KiCad project, checked net by net. Works with KiCad closed.

    Every sheet becomes a sheet; parts keep designators, values, pad numbers
    and pin names, gates become units, supply symbols power symbols, and net
    labels labels. KiCad's netlist of the result is compared with the pins
    and pads Eagle stores for every net.

    `board`: the .brd; by default the one of the same name beside the
    schematic, False for none. Its footprints are linked to the symbols, take
    their names and go to a project library, and its nets are compared with
    the schematic's. `aligned` is true when schematic, board and source all
    agree; `schematic_aligned` and `board` say it apart. Without a board,
    Eagle's package name stays in the Eagle_Package field. A .brd without its
    schematic goes to import_board. Eagle's modules are not read.

    The project goes to `output_dir` (default `<name>_kicad` beside the
    file), which must be empty unless `overwrite`; the full report is
    `import_report.json` there. `mode` and `project` add the sheets to an
    existing project instead, without the board, as in import_pdf ('auto':
    a single sheet without a board goes to the project open in KiCad).
    """
    return _eagle_importer.convert(install(), source, output_dir=output_dir, project_name=project_name,
                                   overwrite=overwrite, mode=mode, project=project, board=board)


@mcp.tool(annotations=EDIT)
@tool_result
def import_easyeda(source: str, output_dir: str | None = None, project_name: str | None = None,
                   overwrite: bool = False, mode: str = "auto", project: str | None = None,
                   board: str | bool | None = None) -> dict:
    """Convert an EasyEDA Standard schematic (.json) and its board into one linked KiCad project, and check it. Works with KiCad closed.

    `source` is the schematic as EasyEDA exports it (File > Export >
    EasyEDA), one sheet or a whole project. Every sheet becomes a sheet;
    parts keep designators, values, pin numbers and names, their package and
    LCSC number in fields, sub-parts (U1.1, U1.2) become units, net flags
    power symbols, net labels and ports labels.

    `board`: the board's .json; by default the one in the same folder that
    holds the schematic's parts, False for none. Its footprints are linked to
    the symbols, take their names and go to a project library, and its nets
    are compared with the schematic's. EasyEDA stores no netlist in a
    schematic: its nets are read from the drawing, and the board, which has
    them, is the independent check. `aligned` is true when all agree;
    `schematic_aligned` and `board` say it apart. A board without its
    schematic goes to import_board. EasyEDA Pro schematics are not read.

    The project goes to `output_dir` (default `<name>_kicad` beside the
    file), which must be empty unless `overwrite`; the full report is
    `import_report.json` there. `mode` and `project` add the sheets to an
    existing project instead, without the board, as in import_pdf ('auto':
    a single sheet without a board goes to the project open in KiCad).
    """
    return _easyeda_importer.convert(install(), source, output_dir=output_dir, project_name=project_name,
                                     overwrite=overwrite, mode=mode, project=project, board=board)


@mcp.tool(annotations=EDIT)
@tool_result
def import_board(source: str, output_dir: str | None = None, project_name: str | None = None,
                 overwrite: bool = False) -> dict:
    """Convert an Eagle, EasyEDA, PADS or Allegro board into a KiCad project, and check it. Works with KiCad closed.

    `source`: an Eagle .brd, an EasyEDA board (Standard .json, Pro .epro or
    .zip), a PADS ASCII .asc, an Allegro .brd or its Fabmaster export. The
    kind is told by the contents. KiCad's own readers convert it: parts,
    pads, nets, tracks, vias, zones and outline.

    For Eagle 6 and later, EasyEDA Standard and PADS the pads each net joins
    are also read from the source and compared: `aligned` is true when all
    match, false with `net_differences`, null where the source cannot be
    read (Allegro, EasyEDA Pro, older Eagle): then check it by eye. `issues`
    lists parts without pads and an open outline; `drc` counts violations.
    Only the board is converted, not its schematic: for an Eagle or
    EasyEDA Standard board that has its schematic use import_eagle or
    import_easyeda, for Altium import_altium, for OrCAD Layout import_orcad.

    The project goes to `output_dir` (default `<name>_kicad` beside the
    file), which must be empty unless `overwrite`; the full report is
    `import_report.json` there.
    """
    return _board_import.convert(install(), source, output_dir=output_dir, project_name=project_name,
                                 overwrite=overwrite)


@mcp.tool(annotations=EDIT)
@tool_result
def import_multisim(source: str, output_dir: str | None = None, project_name: str | None = None,
                    overwrite: bool = False, mode: str = "auto", project: str | None = None) -> dict:
    """Convert an NI Multisim schematic (.ms11 to .ms14) into a KiCad project, checked net by net. Works with KiCad closed.

    Symbols are drawn as Multisim draws them, with designators, values, pins
    and wires; ground symbols become power symbols. KiCad's netlist of the
    result is compared with the nodes Multisim stores for its simulator:
    `aligned` says whether they all match. Simulation models, analyses and
    instrument settings are not converted, and footprints are not either.
    Several sheets become separate sheets, whose connectors must be joined by
    hand. Multisim 10 and earlier store the sheet in a form this tool does
    not know: save the design again in Multisim 11 or later, or use
    import_pdf on a print.

    The project goes to `output_dir` (default `<name>_kicad` beside the
    file), which must be empty unless `overwrite`; the full report is
    `import_report.json` there. `mode` and `project` add the sheets to an
    existing project instead, as in import_pdf ('auto': a single sheet goes
    to the project open in KiCad).
    """
    return _multisim_importer.convert(install(), source, output_dir=output_dir, project_name=project_name,
                                      overwrite=overwrite, mode=mode, project=project)


@mcp.tool(annotations=EDIT)
@tool_result
def import_pdf(source: str, output_dir: str | None = None, project_name: str | None = None,
               overwrite: bool = False, pages: list[int] | None = None, net_scope: str = "global",
               mode: str = "auto", project: str | None = None) -> dict:
    """Rebuild a KiCad project from a schematic PDF printed by any CAD program (Altium, KiCad, OrCAD, Eagle, ...). Works with KiCad closed.

    For when the PDF is all there is. It needs a vector PDF, as CAD programs
    print them; a scanned page is left to import_pdf_image. Lettering plotted
    as short lines is read by OCR (the image extra), listed in
    `text_read_by_ocr_on_pages`: check those names and values; the wiring
    stays exact. The page's own grid is measured,
    straight strokes on it are wires and pins, everything else is symbol
    drawing; colour, where the PDF has it, tells wires apart for certain.
    Parts get their designators, values, pin numbers and names from the text
    beside them; ground and supply symbols, ports and net labels name nets;
    junction dots and no-connect crosses are kept. Each part becomes a
    symbol in the project library <name>.kicad_sym drawn as the PDF drew it,
    placed where it stood, with the wiring on KiCad's 1.27 mm grid. One page
    becomes the root sheet; several become sheets under a root.

    `pages` picks pages (from 1); default all. `net_scope`: 'global' (default)
    joins a net name used on several pages into one net, as flat designs
    mean it; 'page' keeps plain labels to their page, for hierarchical ones.

    `aligned` says KiCad's netlist of the written project equals the netlist
    read from the page, pin by pin: that proves the writing, not the reading.
    `to_review` lists what the reading was unsure of (parts without a
    designator, unprinted pin numbers that had to be guessed, ground symbols
    with no name). Hidden pins and footprints are not in a PDF. The project
    goes to `output_dir` (default `<name>_kicad` beside the PDF), which must
    be empty unless `overwrite`; the full report is `import_report.json` there.

    Where the pages go, `mode`: 'new' makes a new project; 'add' adds each
    page as a new sheet under the root of an existing project, `project` (its
    .kicad_pro, a schematic in it, or its folder) or else the one open in
    KiCad; 'auto' (default) adds a single page to the project open in KiCad
    and makes a new project otherwise (several pages, nothing open, or
    output_dir/project_name given). Added sheets get their symbols in the
    project library <project>_imported; designators the project already uses
    move to 9xx; supply symbols join the project's supplies and net labels
    become global labels. KiCad must reload the schematic (File > Revert):
    save there before importing. The report's `mode_used` and
    `target_reason` say where the pages went and why.
    """
    return _pdf_importer.convert(install(), source, output_dir=output_dir, project_name=project_name,
                                 overwrite=overwrite, pages=pages, net_scope=net_scope, mode=mode, project=project)


@mcp.tool(annotations=EDIT)
@tool_result
def import_image(source: str, output_dir: str | None = None, project_name: str | None = None,
                 overwrite: bool = False, net_scope: str = "global",
                 circuit: dict | None = None, mode: str = "auto",
                 project: str | None = None, dpi: float | None = None) -> dict | list[dict | Image]:
    """Rebuild a KiCad project from a schematic picture: a PNG, JPEG, BMP, TIFF or WebP screenshot, scan or photo. Works with KiCad closed.

    The scale comes from `dpi`, else the image's own DPI, else 300 dpi. It
    matters: dots, wires and text are told apart by their size in mm, and a
    screenshot tagged 72 or 96 dpi reads badly; pass `dpi` (the page's real
    pixels per inch) when the tag is wrong.

    The picture is straightened, its text read by OCR and its lines traced
    into the strokes a vector PDF would hold; the drawing is then read as
    import_pdf reads one (grid measured, parts, pins, wires, junction dots,
    no-connects, labels and supply symbols) and written the same way.

    A page the tracer cannot follow (a photo, a hand drawing, a poor scan, or
    one where fewer than 80% of the designators it read became parts: see
    `trace_check`) is returned instead, as an image, with `needs_reading` and the JSON shape of
    a reading: nothing is written. Read the image and call this tool again
    with the same arguments and `circuit` = that JSON filled in (every part's
    designator, value, and each pin's number, name and net; pins wired
    together share a net name). Those pages are drawn as boxes joined by net
    labels. The report's `reading` says 'trace', 'ai' or 'mixed'; for pages
    the AI read, `aligned` checks the project against the reading given, not
    against the picture. OCR'd values and names deserve a look: see
    `to_review`. Footprints and hidden pins are not in a picture.

    `net_scope` as for import_pdf. The project goes to `output_dir` (default
    `<name>_kicad` beside the source), which must be empty unless
    `overwrite`; the full report is `import_report.json` there.

    Where the pages go, `mode`: 'new' makes a new project; 'add' adds each
    page as a new sheet under the root of an existing project, `project` (its
    .kicad_pro, a schematic in it, or its folder) or else the one open in
    KiCad; 'auto' (default) adds a single page to the project open in KiCad
    and makes a new project otherwise (several pages, nothing open, or
    output_dir/project_name given). Added sheets get their symbols in the
    project library <project>_imported; designators the project already uses
    move to 9xx; supply symbols join the project's supplies and net labels
    become global labels. KiCad must reload the schematic (File > Revert):
    save there before importing. The report's `mode_used` and
    `target_reason` say where the pages went and why.
    """
    return _image_importer.convert_image(install(), source, output_dir=output_dir, project_name=project_name,
                                         overwrite=overwrite, net_scope=net_scope, circuit=circuit, mode=mode,
                                         project=project, dpi=dpi)


@mcp.tool(annotations=EDIT)
@tool_result
def import_pdf_image(source: str, output_dir: str | None = None, project_name: str | None = None,
                     overwrite: bool = False, pages: list[int] | None = None, net_scope: str = "global",
                     dpi: float = 300, circuit: dict | None = None, mode: str = "auto",
                     project: str | None = None) -> dict | list[dict | Image]:
    """Rebuild a KiCad project from a scanned schematic PDF: pages that hold a picture of the drawing, not its lines. Works with KiCad closed.

    Each page is rendered at `dpi` (default 300) and read as import_image
    reads a picture; several pages become sheets under a root, as with
    import_pdf. `pages` picks pages (from 1). Pages drawn in vector form are
    skipped with 'vector: use import_pdf', unless their text was plotted as
    strokes and only OCR can read it.

    The picture is straightened, its text read by OCR and its lines traced
    into the strokes a vector PDF would hold; the drawing is then read as
    import_pdf reads one (grid measured, parts, pins, wires, junction dots,
    no-connects, labels and supply symbols) and written the same way.

    A page the tracer cannot follow (a photo, a hand drawing, a poor scan, or
    one where fewer than 80% of the designators it read became parts: see
    `trace_check`) is returned instead, as an image, with `needs_reading` and the JSON shape of
    a reading: nothing is written. Read the image and call this tool again
    with the same arguments and `circuit` = that JSON filled in (every part's
    designator, value, and each pin's number, name and net; pins wired
    together share a net name). Those pages are drawn as boxes joined by net
    labels. The report's `reading` says 'trace', 'ai' or 'mixed'; for pages
    the AI read, `aligned` checks the project against the reading given, not
    against the picture. OCR'd values and names deserve a look: see
    `to_review`. Footprints and hidden pins are not in a picture.

    `net_scope` as for import_pdf. The project goes to `output_dir` (default
    `<name>_kicad` beside the source), which must be empty unless
    `overwrite`; the full report is `import_report.json` there.

    Where the pages go, `mode`: 'new' makes a new project; 'add' adds each
    page as a new sheet under the root of an existing project, `project` (its
    .kicad_pro, a schematic in it, or its folder) or else the one open in
    KiCad; 'auto' (default) adds a single page to the project open in KiCad
    and makes a new project otherwise (several pages, nothing open, or
    output_dir/project_name given). Added sheets get their symbols in the
    project library <project>_imported; designators the project already uses
    move to 9xx; supply symbols join the project's supplies and net labels
    become global labels. KiCad must reload the schematic (File > Revert):
    save there before importing. The report's `mode_used` and
    `target_reason` say where the pages went and why.
    """
    return _image_importer.convert_pdf_image(install(), source, output_dir=output_dir, project_name=project_name,
                                             overwrite=overwrite, pages=pages, net_scope=net_scope, dpi=dpi,
                                             circuit=circuit, mode=mode, project=project)


# --- symbol libraries ----------------------------------------------------


@mcp.tool(annotations=READ)
@tool_result
def list_symbol_libraries(name: str | None = None, include_paths: bool = False,
                          limit: int = 200, project_dir: str | None = None) -> dict:
    """List the symbol libraries available, resolving KiCad's global and project sym-lib-tables. Filter with a glob pattern on the library name (e.g. '*Wurth*', 'Valve'). Names only unless `include_paths` is set."""
    libs = [lib for lib in symbol_index(project_dir).list_libraries() if _match(lib["name"], name)]
    items = libs if include_paths else [lib["name"] for lib in libs]
    return _cap(items, limit)


@mcp.tool(annotations=READ)
@tool_result
def search_symbols(query: str, library: str | None = None, limit: int = 40,
                   project_dir: str | None = None) -> dict:
    """Search symbol libraries by name substring, e.g. 'ESP32-S3' or 'LM358'. Returns lib_ids usable with get_symbol_pins and create_pinout_schematic."""
    hits = symbol_index(project_dir).search(query, limit=limit, library=library)
    return {"query": query, "count": len(hits), "results": hits}


@mcp.tool(annotations=READ)
@tool_result
def get_symbol_pins(lib_id: str, project_dir: str | None = None) -> dict:
    """Every pin of a library symbol: number, name, electrical type, and position. Use this to learn a part's pinout before wiring it."""
    pins = symbol_index(project_dir).pins(lib_id)
    return {
        "lib_id": lib_id,
        "pin_count": len(pins),
        "pins": [p.to_dict() for p in pins],
    }


@mcp.tool(annotations=ADD)
@schematic_edit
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


@mcp.tool(annotations=READ)
@tool_result
def search_footprints(query: str, library: str | None = None, limit: int = 40,
                      project_dir: str | None = None) -> dict:
    """Search footprint libraries by name substring, e.g. 'SOIC-8' or 'HLK-PM'. Resolves KiCad's global and project fp-lib-tables, so project-local .pretty libraries are included. Returns Library:Name ids for a symbol's Footprint field."""
    hits = footprint_index(project_dir).search(query, limit=limit, library=library)
    return {"query": query, "count": len(hits), "results": hits}


@mcp.tool(annotations=READ)
@tool_result
def get_library_footprint(lib_id: str, project_dir: str | None = None) -> dict:
    """Description, tags, attributes and pad numbers of a library footprint (not the open board -- that is get_footprint). Compare pads with get_symbol_pins before assigning it to a symbol."""
    return footprint_index(project_dir).info(lib_id)


def _properties(node) -> dict[str, str]:
    return {str(p[1]): str(p[2]) for p in sexpr.children(node, "property") if len(p) >= 3}


def _placed_symbol(schematic: str, reference: str) -> tuple[str, list, dict, str]:
    """lib_id, pins (from the copy the sheet embeds), fields and footprint of a placed symbol."""
    from .schematic import hierarchy_symbols
    from .symbols import definition_pins

    hit = next(((s, f) for s, _, f in hierarchy_symbols(schematic) if s.reference == reference), None)
    if hit is None:
        raise ToolInputError(f"No symbol {reference!r} in {Path(schematic).name} or its sheets.",
                             remedy="Use a reference as list_schematic_symbols shows it, e.g. U3.")
    sym, sheet = hit
    block = sexpr.child(Schematic.load(sheet).tree, "lib_symbols")
    node = next((s for s in sexpr.children(block or [], "symbol") if len(s) > 1 and s[1] == sym.lib_id), None)
    if node is None:
        raise ToolInputError(f"{reference}'s symbol {sym.lib_id} is not embedded in {Path(sheet).name}.",
                             remedy="Open and save the sheet in KiCad, or pass `lib_id` instead.")
    return sym.lib_id, definition_pins(node), sym.properties, sym.footprint


def _datasheet_file(given: str | None, fields: dict, project_dir: str) -> tuple[Path, str, str]:
    """The datasheet PDF to read: (local file, where it came from, what it was)."""
    field_value = (fields.get("Datasheet") or "").strip()
    lcsc = next((fields[k].strip() for k in ("LCSC", "LCSC Part", "LCSC Part #", "JLCPCB Part") if fields.get(k)), "")
    if given:
        where, source = given.strip(), "argument"
    elif field_value and field_value != "~":
        where, source = field_value, "Datasheet field"
    elif lcsc:
        where, source = parts.lcsc_part(lcsc).get("datasheet") or "", f"LCSC {lcsc}"
        if not where:
            raise ToolInputError(f"LCSC lists no datasheet for {lcsc}.",
                                 remedy="Pass `datasheet`: the PDF file or its link.")
    else:
        raise ToolInputError("The symbol has no datasheet: its Datasheet field is empty and it has no LCSC part.",
                             remedy="Pass `datasheet` (a PDF file or its link), or set the Datasheet field "
                                    "with set_symbol_fields.")
    if re.match(r"https?://", where, re.I):
        return datasheet_mod.download(where), source, where
    path = Path(where.replace("${KIPRJMOD}", project_dir).replace("$(KIPRJMOD)", project_dir)).expanduser()
    if not path.is_absolute():
        path = Path(project_dir) / path
    if not access.inside_roots(path):
        raise access.PathOutsideRootsError(f"datasheet={where!r} is outside the folders this server may use.")
    if not path.is_file():
        raise ToolInputError(f"The datasheet {where!r} ({source}) is not a file or an http(s) link.",
                             remedy="Pass `datasheet`: the PDF file or its link.")
    return path, source, where


@mcp.tool(annotations=READ_WEB)
@tool_result
def check_datasheet_pins(
    schematic: str | None = None,
    reference: str | None = None,
    lib_id: str | None = None,
    footprint: str | None = None,
    datasheet: str | None = None,
    package: str | None = None,
    pages: list[int] | None = None,
    project_dir: str | None = None,
) -> dict:
    """Compare a symbol's pins and its footprint's pads with the pin table in the part's datasheet PDF.

    Give a placed symbol (`schematic` root + `reference`, e.g. U3) or a
    library symbol (`lib_id`, with `footprint` for the pads). The datasheet
    is `datasheet` (a PDF file or http(s) link), else the symbol's Datasheet
    field, else the datasheet of its LCSC part. Datasheets often hold one
    pinout per package: `package` (e.g. "WSON", "LQFP100") picks one, else
    the footprint's package family, else the one that fits the symbol best;
    the others are listed in `other_pinouts`. `differences` lists each pin
    that is swapped with another, named differently, missing from the
    symbol, not in the datasheet, or without a pad / a pad with no pin.
    Names compare loosely (`DO/IO_{1}` = `DO (IO1)`, `~{CS}` = `/CS` = `CS#`,
    GND = VSS, VCC = VDD), so a reported difference is worth a look; read
    the datasheet page given in `pinout.pages` to confirm. Reads pin tables
    only (not pinout drawings or scans): `verdict` "no_pin_table" says none
    was found. A long datasheet takes a while on first read; `pages` limits
    it, and readings are cached.
    """
    if schematic and reference:
        project_dir = _project_dir_of(schematic, project_dir)
        lib_id, pins, fields, placed_fp = _placed_symbol(schematic, reference)
        footprint = footprint or placed_fp or None
    elif lib_id:
        node = symbol_index(project_dir).definition(lib_id)
        from .symbols import definition_pins
        pins, fields = definition_pins(node), _properties(node)
        footprint = footprint or fields.get("Footprint") or None
        project_dir = project_dir or str(Path.cwd())
    else:
        raise ToolInputError("Name the symbol: `schematic` and `reference`, or `lib_id`.")
    symbol_pins = [(p.number, p.name) for p in pins if p.number]
    pdf, source, where = _datasheet_file(datasheet, fields, project_dir)

    out: dict = {"datasheet": {"source": source, "location": where},
                 "symbol": {"lib_id": lib_id, "reference": reference, "pin_count": len(dict(symbol_pins))}}
    pads = None
    if footprint:
        try:
            info = footprint_index(project_dir).info(footprint)
            pads = info["pads"]
            out["footprint"] = {"lib_id": footprint, "pad_count": info["pad_count"]}
        except KicadMcpError as exc:
            out["footprint"] = {"lib_id": footprint, "error": exc.message}
    found = datasheet_mod.pinouts(pdf, pages)
    chosen = datasheet_mod.choose(found, symbol_pins, package=package, footprint=footprint, pads=pads)
    if chosen is None:
        return {**out, "verdict": "no_pin_table",
                "message": "No pin table found in the datasheet.",
                "remedy": "Pass `pages` with the pin table's pages, or check the pinout by eye: "
                          "pinout drawings and scanned pages are not read."}
    out["pinout"] = chosen.summary()
    out["other_pinouts"] = [p.summary() for p in found if p is not chosen]
    result = {**out, **datasheet_mod.compare(symbol_pins, chosen, pads)}
    if footprint and not package and datasheet_mod.footprint_family(footprint) \
            and not datasheet_mod.same_package(footprint, chosen):
        result["notes"].append(f"No pin table in the datasheet is for the footprint's package; compared with "
                               f"{chosen.label!r}. Pass `package` to compare with another.")
    return result


@mcp.tool(annotations=READ_WEB)
@tool_result
def read_datasheet(datasheet: str, pages: list[int] | None = None, search: str | None = None,
                   render: list[int] | None = None, mpn: str | None = None, dpi: int = 150,
                   max_chars: int = 20000):
    """Read a part's datasheet: its text by page or around a search term, and pages as pictures.

    `datasheet` is an LCSC number (C534356: its datasheet is fetched), a
    link to a PDF, or a PDF file; downloads and readings are cached. Without
    more it returns the text from page 1 up to `max_chars`, a table row per
    line, and `next_page` when there is more (a long manual also stops after
    some 40 s: ask again from there). `search` ("RDS(on)", "saturation")
    returns only the matching lines and those around them;
    `pages` limits both. `render` returns pages (up to 6) as pictures, for
    curves, drawings, scans and tables whose columns the text leaves
    unclear; with it the text comes only if `pages` or `search` is given.
    `mpn` (for an LCSC number, its own) is looked for in the text: `warnings`
    says when it is not there, so the values may be another part's. Values
    are not interpreted: read their conditions, and check units on the picture
    when they look odd (some PDFs give Ω as W, so mΩ reads mW). To compare a
    symbol's pins use check_datasheet_pins.
    """
    given = datasheet.strip()
    if re.fullmatch(r"[Cc]\d+", given):
        part = parts.lcsc_part(given)
        mpn = mpn or part.get("mpn") or None
        pdf, source, where = _datasheet_file(None, {"LCSC": given.upper()}, str(Path.cwd()))
    else:
        pdf, source, where = _datasheet_file(given, {}, str(Path.cwd()))
    out = {"datasheet": {"source": source, "location": where},
           **datasheet_mod.read_text(pdf, pages, search, mpn, max_chars, text=bool(pages) or not render)}
    if not render:
        return out
    pictures = datasheet_mod.render_pages(pdf, render, dpi)
    out["rendered_pages"] = render
    return [out, *(Image(data=p, format="png") for p in pictures)]


# --- generation ----------------------------------------------------------


@mcp.tool(annotations=ADD)
@schematic_edit
@tool_result
def create_firmware_schematic(output: str, mcu_lib_id: str, code: str,
                              reference: str = "U1") -> dict:
    """Create a new standalone 3.3V schematic from literal PIN_NAME definitions and usage.

    Infer LEDs, buttons, potentiometers, DHT22, SPI, UART, I2C (SSD1306, BH1750, SHT31),
    relay modules, two-input motor drivers and servos. Review assumptions, connector
    order, unresolved nets and skipped_lines before building.
    """
    from . import peripherals
    dest = Path(output).resolve()
    if dest.suffix != ".kicad_sch" or dest.exists():
        raise ToolInputError("Choose a new .kicad_sch path.")
    plan = peripherals.infer(code)
    index = symbol_index(dest.parent)
    assignments = peripherals.cortex.resolve(plan["assignments"], index.pins(mcu_lib_id), mcu_lib_id)
    with tempfile.TemporaryDirectory(prefix="firmware-") as tmp:
        sheet = Path(tmp) / dest.name
        result = generate_pinout_schematic(index, str(sheet), mcu_lib_id, assignments,
                                           mcu_reference=reference)
        if result["unmatched_assignments"]:
            raise ToolInputError(f"Unknown MCU pins: {result['unmatched_assignments']}")
        editor = SchematicEditor.load(sheet)
        external = []
        for lib, value, pins in plan.pop("parts"):
            part = editor.place_symbol(index, lib, pins, value=value)
            if part["unmatched_assignments"]:
                raise ToolInputError(f"Unknown pins on {lib}: {part['unmatched_assignments']}")
            external.append(part)
        editor.save()
        content = sheet.read_bytes()
        with dest.open("xb") as file:
            file.write(content)
    return {**result, **plan, "schematic": str(dest), "external": external}


@mcp.tool(annotations=READ)
@tool_result
def generate_peripheral_firmware(path: str, reference: str = "U1", target: str = "esp32",
                                 variant: str | None = None) -> dict:
    """Generate esp32, micropython, stm32 (Cube HAL C) or cortex_m (portable C) diagnostics.

    cortex_m also returns board files for a complete bare-metal build (STM32F0/F1/F3/F4/F7/G0/G4/L4,
    nRF52, LPC17xx, KL25Z, SAMD21, RP2040, RP2350, EFM32G). For other MCUs `board` is null: supply cm_*.
    stm32 supports LEDs and grounded buttons. Verify the MCU, clocks and pin polarity before flashing.

    Handle LEDs, buttons, DHT22, pots, SPI, UART, SSD1306, BH1750, SHT31 and actuator
    headers. Relay, H-bridge and servo functions require explicit activation.
    """
    from . import peripherals
    data = _read_schematic_netlist(path, variant)
    if "error" in data:
        return data
    return peripherals.generate(data, reference, target)


@mcp.tool(annotations=READ)
@tool_result
def extract_firmware_pinout(source: str) -> dict:
    """Read literal PIN_LED, LED_PIN or STM32CubeMX LED_Pin/LED_GPIO_Port declarations.

    Also the pin macros of the Nordic, NXP, Microchip (ASF4, avr-libc, XC8, MCC),
    Raspberry Pi and Silicon Labs toolchains.

    Review assignments and skipped_lines before passing assignments to create_pinout_schematic.
    No preprocessing or execution. Numeric values are GPIO IDs, including for Arduino.
    """
    return firmware.extract(source)


@mcp.tool(annotations=EDIT)
@schematic_edit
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
    index = symbol_index(_project_dir_of(output, project_dir))
    if mcu_lib_id.startswith("MCU_Microchip_"):    # firmware says PB6 or RB0, the symbol XTAL1/PB6
        from . import cortex
        assignments = cortex.resolve(assignments, index.pins(mcu_lib_id), mcu_lib_id)
    return generate_pinout_schematic(
        index, output, mcu_lib_id, assignments,
        title=title, mcu_reference=reference, mcu_footprint=footprint,
        connect_power=connect_power, global_nets=global_nets,
    )


# --- editing existing schematics -----------------------------------------


@mcp.tool(annotations=ADD)
@schematic_edit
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
    library_fields: bool | None = None,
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
    `library_fields` puts Reference and Value where the library draws them
    (beside the body) rather than above and below the outermost pins; it is
    the default for a part of two pins.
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


@mcp.tool(annotations=EDIT)
@schematic_edit
@tool_result
def draw_circuit(
    path: str,
    symbols: list[dict],
    notes: list[dict] | None = None,
    layout: bool = True,
    global_nets: list[str] | None = None,
    project_dir: str | None = None,
) -> dict:
    """Draw a whole circuit on a sheet in one call: every part with its nets, laid out to be read. Prefer it to add_symbol_to_schematic for more than a few parts.

    `symbols`: [{"lib_id", "assignments": {pin name or number: net}, "value"?,
    "reference"?, "footprint"?, "block"?, "dnp"?, "fields"?, "unit"?}], nets
    joined as in add_symbol_to_schematic. `block` is the title of the frame the
    part goes in, one per function; frames already on the sheet keep their
    parts. `notes`: [{"text", "block"?, "size"?, "x"?, "y"?}].

    The sheet is then laid out as auto_layout_schematic mode="rails" does
    (supplies up, ground down, signal left to right, blocks in the order first
    named, PWR_FLAGs added), on larger paper if it does not fit, and checked by KiCad: on any
    error nothing is written. That re-places the parts already there too;
    layout=False leaves them and puts the new ones in free spots.
    `legibility` should come back with no overlaps and nothing backwards;
    then look at it once with schematic_audit.
    """
    folder = _project_dir_of(path, project_dir)
    result = draw.draw_circuit(install(), symbol_index(folder), path, symbols, notes=notes, layout=layout,
                               global_nets=global_nets)
    warnings = [w for w in (footprint_warning(footprint_index(folder), s.get("footprint") or "") for s in symbols) if w]
    if warnings:
        result["warnings"] = sorted(set(warnings))
    return result


@mcp.tool(annotations=SET)
@schematic_edit
@tool_result
def set_title_block(
    path: str,
    title: str | None = None,
    date: str | None = None,
    revision: str | None = None,
    company: str | None = None,
    comments: dict[str, str] | None = None,
) -> dict:
    """Fill in the title block of a .kicad_sch sheet: title, date, revision, company and comments.

    Only what is given changes; "" empties a field. `date` is written as
    given, "today" as today's date. `comments` is {"1": text, ... "9": text}.
    """
    editor = SchematicEditor.load(path)
    result = draw.set_title_block(editor, {"title": title, "date": date, "rev": revision, "company": company}, comments)
    editor.save()
    return {"schematic": str(editor.path), **result}


@mcp.tool(annotations=EDIT)
@schematic_edit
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


@mcp.tool(annotations=SET)
@schematic_edit
@tool_result
def set_symbol_fields(
    path: str,
    reference: str,
    fields: dict[str, str] | None = None,
    dnp: bool | None = None,
    visible: dict[str, bool] | None = None,
    project_dir: str | None = None,
) -> dict:
    """Set fields of an already-placed symbol: Value, Footprint, Datasheet, or any custom field (MPN, ...).

    `dnp` marks the part "do not populate" (KiCad crosses it out and leaves it
    out of assembly), or takes the mark off. `visible` shows or hides fields,
    e.g. {"Footprint": false, "MPN": true}.

    Applies to every unit of a multi-unit part. Fields the symbol lacks are
    added hidden. Renaming via {"Reference": "J5"} updates KiCad's annotation
    record too and refuses a reference already in use on any sheet of the
    project. A Footprint that the
    project's fp-lib-table cannot resolve is written but reported in
    warnings, with the same footprint under a library that does resolve.
    """
    editor = SchematicEditor.load(path)
    if not fields and dnp is None and not visible:
        raise ToolInputError("Nothing to set: give fields, dnp or visible.")
    result = editor.set_fields(
        reference, fields or {}, footprints=footprint_index(_project_dir_of(path, project_dir)),
    )
    if dnp is not None or visible:
        result.update(editor.set_shown(result["reference"], dnp=dnp, visible=visible))
    editor.save()
    result["schematic"] = str(editor.path)
    return result


@mcp.tool(annotations=EDIT)
@schematic_edit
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


@mcp.tool(annotations=EDIT)
@schematic_edit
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


@mcp.tool(annotations=EDIT)
@schematic_edit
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


@mcp.tool(annotations=EDIT)
@schematic_edit
@tool_result
def edit_notes(path: str, replacements: dict[str, str] | None = None, dry_run: bool = False,
               add: list[dict] | None = None) -> dict:
    """Rewrite text in a sheet's notes -- free text and text boxes -- e.g. {"spare GPIO8, 9": "spare GPIO35-42"}.

    `add` writes new notes: [{"text", "x"?, "y"?, "size"?, "block"?}], with
    their upper left corner at x, y; without, in free room of the frame titled
    `block`, or under the drawing.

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
    if not replacements and not add:
        raise ToolInputError("Nothing to do: give replacements, add, or both.")
    result = editor.edit_notes(replacements) if replacements else {"edited": [], "removed": [], "warnings": []}
    if add:
        result["added"] = draw.add_notes(editor, symbol_index(_project_dir_of(path, None)), add)
    if not dry_run:
        editor.save()
    result["written"] = not dry_run
    result["schematic"] = str(editor.path)
    return result


@mcp.tool(annotations=EDIT)
@schematic_edit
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


@mcp.tool(annotations=READ)
@tool_result
def schematic_audit(
    path: str,
    region: list[float] | None = None,
    max_items: int = 50,
    picture: bool = True,
    project_dir: str | None = None,
):
    """Find where a drawn sheet reads badly, before tidying it or calling it done.

    `legibility` lists what cannot be read: overlaps (a text on another text,
    a part or a wire, parts on each other, a wire through a part) with names
    and position, and parts drawn backwards (signal right to left); a finished
    sheet has none. Then, worst first: crossings (wires of two nets crossing with no
    connection), long_wires (a net's drawn wire against the shortest tree
    through its pins: detour above 1.5, or a run over 50 mm), label_joins
    (a net split into pieces joined by labels, the pieces within 40 mm:
    route_nets can draw them), far_parts (parts far from the other pins on
    their nets). `region` [x1, y1, x2, y2] in mm keeps the findings inside
    it; totals cover the sheet. With `picture`, a PNG of the region as KiCad
    draws it, crossings and overlaps ringed and long wires marked. Reads only. Then fix with
    redraw_nets, move_symbols or route_nets.
    """
    netlist = _read_schematic_netlist(path, None)
    if "error" in netlist:
        return netlist
    editor = SchematicEditor.load(path)
    index = symbol_index(_project_dir_of(path, project_dir))
    geom = tidy.SheetGeometry.load(editor, index, netlist)
    box = tuple(region) if region else None
    report = tidy.audit(geom, region=box, max_items=max_items)
    report["legibility"] = legibility.review(editor, index, region=box, max_items=max_items)
    report["schematic"] = str(editor.path)
    if not picture:
        return report
    marks, area = tidy_view.marks(report), box or legibility.extent(editor, index)
    png = (tidy_view.kicad_image(install(), editor.path, area, marks) if area else None) or \
        tidy_view.sheet_image(geom, editor, index, box, marks)
    return [report, Image(data=png, format="png")]


@mcp.tool(annotations=EDIT)
@schematic_edit
@tool_result
def redraw_nets(
    path: str,
    nets: list[str],
    dry_run: bool = False,
    picture: bool = True,
    project_dir: str | None = None,
):
    """Draw named nets again, shorter: for a wire that detours or crosses others.

    Each net's drawn wires, junctions and local labels are taken away and the
    net is routed afresh pin to pin as one tree, keeping one label with its
    name; pins, power symbols, PWR_FLAGs and global/hierarchical labels stay
    and are wired into the new tree. Power nets and nets not wholly on this
    sheet are skipped; so is a net the redraw would not improve (more
    crossings, longer, or no better), left as drawn. Checked with kicad-cli
    before writing (identical netlist, no new ERC violations), else nothing
    is written. Returns the audit totals before and after and, with
    `picture`, PNGs of the area before and after. Find candidates with
    schematic_audit's long_wires and crossings.
    """
    result = wiring.redraw_and_verify(
        install(), symbol_index(_project_dir_of(path, project_dir)), path, nets,
        dry_run=dry_run, pictures=picture)
    shots = result.pop("pictures", None)
    if not shots:
        return result
    return [result, *(Image(data=png, format="png") for png in shots)]


@mcp.tool(annotations=EDIT)
@schematic_edit
@tool_result
def change_symbols(
    path: str,
    changes: list[dict],
    dry_run: bool = False,
    project_dir: str | None = None,
) -> dict:
    """Give placed parts another library symbol (real ones for generic boxes), nets kept.

    changes: [{"references": ["R*", "C7"], "lib_id": "Device:R"}], the last match wins. Pins pair
    by number (check get_symbol_pins). If pins move, the sheet is laid out as mode="rails".
    Parts of several units are refused.
    """
    return change_mod.change_and_verify(
        install(), symbol_index(_project_dir_of(path, project_dir)), path, changes, dry_run=dry_run)


@mcp.tool(annotations=EDIT)
@schematic_edit
@tool_result
def move_symbols(
    path: str,
    moves: list[dict],
    dry_run: bool = False,
    picture: bool = True,
    project_dir: str | None = None,
):
    """Move parts on a drawn sheet and keep every connection: for a tidier layout.

    `moves` is a list of {reference, unit?, to: [x, y] | by: [dx, dy],
    angle?: 0|90|180|270, mirror?: "x"|"y"|"none"}; without mirror it stays as
    it is, "none" undoes one. All of them are applied and
    checked together, so two parts can swap places. Wiring that reaches only
    moved pins (a GND symbol on a foot, the wire between parts moved by the
    same offset) travels with them; between parts moved apart it is drawn again. A run into wiring that stays is cut back to where it
    met the rest and drawn again from the moved pin to that same piece; a
    power net gets its own power symbol instead, and if no path is found a
    label with the net's name is used and reported in `fallbacks`. Refused,
    changing nothing, when a moved pin would land on another net's wire, pin
    or label, or a body on another part. Checked with kicad-cli before
    writing (identical netlist, no new ERC violations), else nothing is
    written. Returns the audit totals before and after and, with `picture`,
    PNGs of the area before and after. Use schematic_audit first to see
    where crossings and long runs are.
    """
    result = moves_mod.move_and_verify(
        install(), symbol_index(_project_dir_of(path, project_dir)), path, moves,
        dry_run=dry_run, pictures=picture)
    shots = result.pop("pictures", None)
    if not shots:
        return result
    return [result, *(Image(data=png, format="png") for png in shots)]


@mcp.tool(annotations=EDIT)
@tool_result
def route_nets(
    path: str,
    nets: list[str] | None = None,
    max_length: float | None = None,
    dry_run: bool = False,
    blocks: bool = False,
    project_dir: str | None = None,
) -> dict:
    """Replace net labels with drawn wires -- the LAST step, after placement, labelling and ERC are done.

    Routing runs locally in this server; pass only the file. Every signal net
    connected purely by local labels is wired pin to pin around the parts
    and keeps one label with its name. A net already drawn in part keeps its
    wires and one label on them; its other labels (and wire left dangling
    without them) go, and new wires join the rest to the drawing, with
    junctions. Power nets and global/hierarchical labels are left alone. `nets` limits it to named nets;
    `max_length` (mm) keeps longer routes as labels. `blocks` draws wires only
    inside each frame (without frames, between pins near each other): a net
    that goes on elsewhere keeps its name on them. The result is checked
    with kicad-cli before writing -- identical netlist, no new ERC
    violations -- and discarded otherwise, leaving the file untouched.
    `dry_run` runs the same checks without writing.
    """
    return wiring.route_and_verify(
        install(), symbol_index(_project_dir_of(path, project_dir)), path,
        nets=nets, max_length=max_length, dry_run=dry_run, blocks=blocks,
    )


@mcp.tool(annotations=ADD)
@schematic_edit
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


@mcp.tool(annotations=EDIT)
@schematic_edit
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


@mcp.tool(annotations=ADD)
@schematic_edit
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


@mcp.tool(annotations=ADD)
@schematic_edit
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


def _live_for(board: str, *, required: bool = False, session: Session | None = None):
    """The board open in KiCad when it is the file `board`.

    With `required`, raise if the live board cannot be used. Otherwise
    return None so the caller can edit the requested file and tell the user
    to reload it when it is open in KiCad.
    """
    session = session or SESSION
    try:
        if required or access.POLICY.roots:
            live, where = session.board_with_path()
        else:
            live = session.board()
            reported = pcb_live.file_path(live)
            where = Path(reported).resolve() if reported and Path(reported).is_absolute() else None
    except Exception:  # noqa: BLE001 - no KiCad, no editor: work on the file
        if required:
            raise
        return None
    try:
        same = where is not None and where == Path(board).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        same = False
    if required and not same:
        raise ToolInputError("Live placement requires the requested PCB to be open in KiCad.",
                             remedy="Open the requested saved PCB in the PCB editor and retry.")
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
        if out.get("applied", True) and not out.get("live"):
            out.update(notify.reload_notice(board))
        return out

    return wrapper


@mcp.tool(annotations=EDIT)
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
    in rows below the board for place_footprints. Tracks are left where they are;
    the copper of a net that was only renamed takes the new name (`renamed_nets`): refill
    its zones with fill_zones.

    Returns the references added, replaced, updated and removed, plus
    `without_footprint` (empty Footprint field) and `unresolved` (the field
    names something no library has) -- those parts are not on the board.
    A board open in KiCad is written too and must be reloaded there (File > Revert);
    the user is alerted on screen.
    """
    sch = Path(schematic)
    return board_edit.update_from_schematic(install(), schematic, board)


_PLACEMENT_LOCK = threading.Lock()
# A second Req0 request can cancel an outstanding reply on the same socket.
# Live-required placements use their own client so reads cannot do that.
_PLACEMENT_SESSION = Session()


@mcp.tool(annotations=EDIT)
@tool_result
@alerts_board_edit
def place_footprints(board: str, placements: list[dict], drag_tracks: bool = False) -> dict:
    """Move, turn and flip footprints on a .kicad_pcb.

    When `board` is the file open in KiCad's PCB editor the change is made
    there, live, as one undo step (save it from KiCad); otherwise the file is
    edited, and if KiCad has it open the user is alerted to reload it. If the
    server started with --require-live-placement, the live editor is required.

    Each placement is {"reference", "x", "y", "angle", "side"}: `x`/`y` in mm
    put the footprint's origin there (both or neither), `angle` in degrees
    counter-clockwise as KiCad shows it, `side` "front" or "back". On a live
    board, put all edits to a footprint changing sides in one placement. With
    `drag_tracks` the track ends sitting on the footprint's pads move with
    them, so the routing stays joined (check the stretched tracks with
    run_drc); otherwise tracks stay put. On a file it returns each footprint's
    box (pads and graphics, without texts), which is what to check for overlaps.
    """
    # Serialize placement lookups and commits against other placements.
    with _PLACEMENT_LOCK:
        required = access.POLICY.require_live_placement
        live = _live_for(board, required=required, session=_PLACEMENT_SESSION if required else None)
        if live is not None:
            return _place_live(live, board, placements, drag_tracks)
    return board_edit.place_footprints(board, placements, drag_tracks)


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


@mcp.tool(annotations=ADD)
@tool_result
@alerts_board_edit
def add_board_footprint(board: str, lib_id: str, reference: str, x: float, y: float,
                        angle: float = 0.0, value: str | None = None) -> dict:
    """Put a footprint that has no schematic symbol on a .kicad_pcb: a mounting hole, a fiducial, a logo.

    It is marked "not in schematic", so update_board_from_schematic leaves it.
    `lib_id` is "Library:Name", e.g. "MountingHole:MountingHole_3.2mm_M3".
    """
    return board_edit.add_footprint(install(), board, lib_id, reference, x, y, angle=angle, value=value)


@mcp.tool(annotations=SET)
@tool_result
@alerts_board_edit
def set_board_outline(board: str, x: float, y: float, width: float, height: float,
                      corner_radius: float = 0.0) -> dict:
    """Replace the outline of a .kicad_pcb with a rectangle on Edge.Cuts, in mm, its top left corner at (x, y).

    Every shape on Edge.Cuts goes, cutouts included. `corner_radius` rounds the corners.
    """
    return board_edit.set_outline(board, x, y, width, height, corner_radius=corner_radius)


@mcp.tool(annotations=EDIT)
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


@mcp.tool(annotations=SET)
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


@mcp.tool(annotations=EDIT)
@tool_result
@alerts_board_edit
def route_board(board: str, router: str = "grid", nets: list[str] | None = None,
                exclude: list[str] | None = None, first: list[str] | None = None,
                grid: float = 0.635, via_cost: float = 10.0,
                layer_cost: list[float] | None = None, allow_vias: bool = True,
                passes: int | None = None, edge_clearance: float | None = None,
                keep_existing: bool = False, threads: int | None = None,
                optimize: bool = True, timeout: float = 600.0, dry_run: bool = False,
                allow_partial: bool = False) -> dict:
    """Autoroute a .kicad_pcb with the built-in grid router or with Freerouting.

    `router` is "grid" (built in, default) or "freerouting": Freerouting
    pushes and rips up tracks, so it completes dense SMD boards the grid router
    cannot. It needs Freerouting installed (kicad_status says; install_freerouting
    installs the latest). With it: every net is routed (`nets`, `exclude` and
    `first` are refused); boards with locked tracks or vias are refused.
    Without `keep_existing` all tracks are taken up first.
    `passes` caps its autorouter passes (default 100), `threads` its threads
    (default all cores), `optimize` False skips its optimizer pass, and
    `timeout` (s) stops it, losing the run. It follows net class widths,
    clearances and via sizes, not the .kicad_dru custom rules. The rest of
    this text is about the grid router.

    When `board` is the file open in KiCad's PCB editor the routing is planned
    on a copy and laid on the open board, live, as one undo step (save it from
    KiCad); otherwise the file is edited, and if KiCad has it open the user is
    alerted to reload it.
    For either router, `dry_run=True` previews the open board through a read-only
    IPC snapshot when supported and otherwise previews the saved board. The
    result identifies `snapshot` as `live_board` or `saved_board`. Both previews
    use saved project settings and leave the board and project files intact.

    Tracks get the width of their net class and keep its clearance (the larger
    of the two classes'), and the board's custom rules in the .kicad_dru beside
    it on top: clearance, physical_clearance and hole_clearance between nets
    and to holes, edge_clearance, track_width, and disallowed tracks or vias
    per layer and net. A rule whose condition uses something the reader does
    not model is skipped and listed in `rules_not_understood`.

    `nets` and `exclude` are names or globs. Without `keep_existing` the unlocked
    tracks on the chosen nets are taken up and routed again; with it they stay, and
    only what is missing is added, joining each net's islands of copper
    (pads and existing tracks) into one. The rest of the board is routed
    around. Short nets go first unless `first` names the ones to lead. `grid`
    in mm is the lattice tracks run on, at 45 degree steps: finer finds more
    ways through and takes longer. `layer_cost` is a cost per copper layer,
    front first ([3, 1] keeps tracks on the back where it can); `via_cost` is
    in mm of track; `allow_vias` False changes layer only at through-hole
    pads.

    For both routers, `applied` says whether the board was changed. A route
    that leaves connections open (or, with Freerouting, reports violations) is
    returned for diagnosis and not applied, unless `allow_partial`: then what
    was routed is laid and the result says `partial`. Tracks taken up for a net
    that then failed are gone in that case; use `keep_existing` to keep them.
    Locked copper always stays.

    Filled copper zones, text and graphics drawn in copper, and track/via keepout
    areas constrain the search. If a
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
                  optimize=optimize, timeout=timeout, dry_run=dry_run, allow_partial=allow_partial)
        live = _live_for(board)
        if live is not None:
            return board_edit.freeroute_live(live, Path(board).resolve(), **fr)
        return board_edit.freeroute(board, **fr)
    if router != "grid":
        raise ToolInputError(f"Unknown router {router!r}.", remedy="Use 'grid' or 'freerouting'.")
    live = _live_for(board)
    if live is not None:
        return board_edit.route_live(live, Path(board).resolve(), dry_run=dry_run,
                                     allow_partial=allow_partial, **options)
    return board_edit.route(board, dry_run=dry_run, allow_partial=allow_partial, **options)


@mcp.tool(annotations=_hints(False, idempotent=True))
@tool_result
def enable_dialogs(enabled: bool = True) -> dict:
    """Have this server speak to the user in dialogs on the PC's screen, or (false) only through you.

    Dialogs say when a design open in KiCad must be reloaded, a board edit failed, photos are needed or a phone's
    stream stopped. Without them pass on to the user what results carry in `pass_on_to_the_user`, `tell_the_operator`
    and `kicad_reload`. The choice is saved; kicad_status shows it.
    """
    return notify.enable(enabled)


@mcp.tool(annotations=INSTALL)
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


@mcp.tool(annotations=INSTALL)
@tool_result
def install_phone_relay(force: bool = False) -> dict:
    """Install MediaMTX, for start_board_scan(camera_source="pwa").

    Downloads its latest release for this platform (Windows, macOS, Linux) from
    github.com/bluenviron/mediamtx, checks it against its published SHA-256 and keeps it in a folder
    of its own. It runs only during a scan, with a temporary public address opened by the system's
    ssh through srv.us or localhost.run (free, no account), so the phone needs no certificate. Does
    nothing when the latest is installed, unless `force`.
    """
    from . import phone_relay  # noqa: PLC0415
    return phone_relay.install(force)


@mcp.tool(annotations=EDIT)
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


# --- drawing on the board ---------------------------------------------------


def _lay_live(board: str, tracks: list[tuple], vias: list[tuple], message: str) -> dict | None:
    live = _live_for(board)
    if live is None:
        return None
    pcb_live.apply_route(live, [], tracks, vias, message=message)
    return {"board": str(Path(board).resolve()), "live": True, "tracks_added": len(tracks),
            "vias_added": len(vias)}


@mcp.tool(annotations=ADD)
@tool_result
@alerts_board_edit
def add_tracks(board: str, tracks: list[dict] | None = None, vias: list[dict] | None = None) -> dict:
    """Draw tracks and vias on a .kicad_pcb by hand, in mm.

    Each track is {"net", "layer", "points": [[x, y], [x, y], ...], "width"}:
    a polyline, one segment per pair of points. Each via is {"net", "x", "y",
    "diameter", "drill"}. A width or via size left out is the net's class
    value, as KiCad's router would use. Net names may omit the sheet path
    ("OUT" finds "/OUT"). For whole nets use route_board; this is for the
    tracks you want exactly where you say. Check with run_drc.

    When `board` is the file open in KiCad's PCB editor they are laid there,
    live, as one undo step; otherwise in the file (reload alert if KiCad has it open).
    """
    with pcb_file._LOCK:
        pcb = pcb_file.load(board)
        segs = copper.plan_tracks(pcb, tracks or [])
        holes = copper.plan_vias(pcb, vias or [])
    live = _lay_live(board, segs, holes, "Add tracks")
    if live is not None:
        return live
    return copper.add_tracks_vias(board, tracks, vias)


@mcp.tool(annotations=ADD)
@tool_result
@alerts_board_edit
def add_thermal_vias(board: str, reference: str, pad: str | None = None, rows: int = 0, cols: int = 0,
                     pitch: float | None = None, diameter: float = 0.6, drill: float = 0.3,
                     net: str | None = None) -> dict:
    """Stitch a grid of vias into a footprint's pad -- the exposed/thermal pad of a QFN, a regulator's tab.

    `pad` defaults to the footprint's largest pad. `rows`/`cols` 0 fit as many
    as the pad holds at `pitch` (default twice the diameter, at least 1 mm).
    The vias take the pad's net unless `net` says otherwise. Live on the open
    board as one undo step, or in the file.
    """
    with pcb_file._LOCK:
        pcb = pcb_file.load(board)
        grid = copper.thermal_via_grid(pcb, reference, pad, rows, cols, pitch, diameter, drill, net)
        holes = copper.plan_vias(pcb, grid)
    live = _lay_live(board, [], holes, f"Thermal vias {reference}")
    if live is not None:
        return {**live, "vias": grid}
    out = copper.add_tracks_vias(board, None, grid)
    out["vias"] = grid
    return out


@mcp.tool(annotations=EDIT)
@tool_result
@alerts_board_edit
def add_teardrops(board: str, include: list[str] | None = None, length_ratio: float = 0.5,
                  max_length: float = 1.0, width_ratio: float = 1.0, max_width: float = 2.0,
                  curved: bool = True, nets: list[str] | None = None) -> dict:
    """Add teardrops where tracks meet vias and pads, as KiCad's own teardrop zones. Edits the file.

    `include` any of "via", "pth" (through-hole pads), "smd" (default via and
    pth). Each teardrop is `length_ratio` of the pad/via size long (at most
    `max_length` mm) and `width_ratio` of it wide (at most `max_width` mm),
    with curved sides unless `curved` is False; tracks nearly as wide as the
    pad and stubs too short get none (counted in `skipped`). `nets` limits it
    to those nets. Teardrops this tool or KiCad made before are replaced, and
    zones are refilled; KiCad keeps them as teardrops (Edit > Teardrops
    manages them afterwards). remove_teardrops takes them away.
    """
    return finishing.add_teardrops(board, include=include, length_ratio=length_ratio, max_length=max_length,
                                   width_ratio=width_ratio, max_width=max_width, curved=curved, nets=nets)


@mcp.tool(annotations=SET)
@tool_result
@alerts_board_edit
def remove_teardrops(board: str) -> dict:
    """Remove every teardrop from a board (KiCad's and this server's). Edits the file."""
    return finishing.remove_teardrops(board)


@mcp.tool(annotations=EDIT)
@tool_result
@alerts_board_edit
def tune_length(board: str, net: str, target_length: float | None = None, match: str | None = None,
                tolerance: float = 0.05, max_amplitude: float = 2.0, gap: float | None = None,
                layer: str | None = None, apply: bool = True) -> dict:
    """Lengthen a routed net with meanders to a target length, or to match another net. Edits the file.

    Give `target_length` in mm, or `match`: the name of a net whose routed
    length to reach (for a clock against its data, one half of a pair against
    the other). The longest straight segments get trombone meanders of at
    most `max_amplitude` mm, legs `gap` mm apart (default the net class clearance, at least a track width), each
    checked against the other nets' copper with the net class clearance and
    against the board edge; segments where they would not fit are left alone,
    and `short_by_mm` says what could not be added. Stops within `tolerance`
    mm. A net already longer than the target is reported, not shortened.
    `apply` False only plans it. net_lengths reports lengths afterwards.
    """
    plan = finishing.tune_length(board, net, target_length=target_length, match=match, tolerance=tolerance,
                                 max_amplitude=max_amplitude, gap=gap, layer=layer)
    if "tracks" not in plan:
        return plan
    if not apply:
        return {**plan["result"], "applied": False}
    return {**finishing.apply_tuning(plan), "applied": True}


@mcp.tool(annotations=ADD)
@tool_result
@alerts_board_edit
def add_zone(board: str, net: str | None, layers: list[str], points: list[list[float]] | str | None = None,
             rect: dict | None = None, inset: float = 0.0, name: str = "", clearance: float | None = None,
             min_thickness: float | None = None, connection: str = "thermal",
             thermal_gap: float | None = None, thermal_spoke: float | None = None, priority: int = 0,
             remove_islands: str = "always", min_island_area: float | None = None,
             hatched: bool = False, fill: bool = True) -> dict:
    """Pour a copper zone (ground or power plane, a local pour) on a .kicad_pcb and fill it.

    The area is `points` ([[x, y], ...] mm), a `rect` {"x", "y", "width",
    "height"}, or points="board" for the board outline shrunk by `inset` mm.
    `layers` copper layers (["B.Cu"], or ["In1.Cu"] for an inner plane).
    `connection` how pads join it: thermal (spokes, `thermal_gap` and
    `thermal_spoke` mm), solid, none or tht_thermal (thermal only for
    through-hole). `priority` higher wins where zones overlap. `clearance`,
    `min_thickness` mm; `remove_islands` always, never or area (with
    `min_island_area` mm²); `hatched` for a hatch fill. Returns the filled
    area. Written to the file (reload alert if KiCad has it open).
    """
    return copper.add_zone(board, net, layers, points=points, rect=rect, inset=inset, name=name,
                           clearance=clearance, min_thickness=min_thickness, connection=connection,
                           thermal_gap=thermal_gap, thermal_spoke=thermal_spoke, priority=priority,
                           remove_islands=remove_islands, min_island_area=min_island_area,
                           hatched=hatched, fill=fill)


@mcp.tool(annotations=ADD)
@tool_result
@alerts_board_edit
def add_rule_area(board: str, layers: list[str], points: list[list[float]] | str | None = None,
                  rect: dict | None = None, inset: float = 0.0, name: str = "", no_tracks: bool = True,
                  no_vias: bool = True, no_pads: bool = False, no_copper_pour: bool = True,
                  no_footprints: bool = False) -> dict:
    """Add a keepout (rule area) to a .kicad_pcb: no tracks, vias, pads, copper pour or footprints inside.

    Area as for add_zone (`points`, `rect`, or "board" with `inset`). Under an
    antenna: no_tracks, no_vias, no_copper_pour on every copper layer. DRC and
    route_board both respect it. Written to the file (reload alert if open in KiCad).
    """
    return copper.add_rule_area(board, layers, points=points, rect=rect, inset=inset, name=name,
                                no_tracks=no_tracks, no_vias=no_vias, no_pads=no_pads,
                                no_copper_pour=no_copper_pour, no_footprints=no_footprints)


@mcp.tool(annotations=SET)
@tool_result
@alerts_board_edit
def fill_zones(board: str) -> dict:
    """Refill every copper zone of a .kicad_pcb (KiCad's "Fill All Zones", B), and report each zone's filled area.

    On the board open in KiCad it refills there, live; otherwise in the file.
    """
    live = _live_for(board)
    if live is not None:
        live.refill_zones(block=True)
        return {"board": str(Path(board).resolve()), "live": True, "zones": len(live.get_zones())}
    return copper.fill_zones(board)


@mcp.tool(annotations=SET)
@tool_result
@alerts_board_edit
def remove_zones(board: str, name: str | None = None, net: str | None = None,
                 rule_areas: bool = False) -> dict:
    """Delete copper zones (or, with `rule_areas`, keepouts) from a .kicad_pcb, by `name` and/or `net` glob.

    list_zones shows them. Written to the file (reload alert if open in KiCad).
    """
    return copper.remove_zones(board, name=name, net=net, rule_areas=rule_areas)


@mcp.tool(annotations=ADD)
@tool_result
@alerts_board_edit
def add_board_text(board: str, text: str, x: float, y: float, layer: str = "F.SilkS", size: float = 1.0,
                   thickness: float | None = None, angle: float = 0.0, bold: bool = False,
                   italic: bool = False, justify: str = "center", knockout: bool = False) -> dict:
    """Write text on a .kicad_pcb: silkscreen labels, a revision, a logo line, copper text.

    `layer` any layer (F.SilkS, B.SilkS, F.Cu, F.Fab, User.Comments...); text on
    a back layer is mirrored so it reads right from below. `size` is the
    character height in mm; `justify` left, center or right; `knockout`
    cuts the text out of a filled box. Text variables like ${REVISION} work.
    Written to the file (reload alert if open in KiCad).
    """
    return copper.add_text(board, text, x, y, layer=layer, size=size, thickness=thickness, angle=angle,
                           bold=bold, italic=italic, justify=justify, knockout=knockout)


@mcp.tool(annotations=ADD)
@tool_result
@alerts_board_edit
def add_board_graphics(board: str, shapes: list[dict]) -> dict:
    """Draw lines, rectangles, circles, arcs and polygons on any layer of a .kicad_pcb, in mm.

    Each shape has "type", "layer" (default F.SilkS) and "width" (line, default 0.15):
    line {"start": [x, y], "end": [x, y]}; rect {"x", "y", "end": [x, y]} or
    {"x", "y", "width_mm", "height_mm"}; circle {"center": [x, y], "radius"};
    arc {"center", "radius", "start_angle", "end_angle"} (degrees, clockwise
    on screen as y grows down); polygon {"points": [[x, y], ...]}. "filled":
    true fills rect, circle and polygon. On Edge.Cuts they make the outline
    and cutouts; on User.Comments notes or V-score lines.
    Written to the file (reload alert if open in KiCad).
    """
    return copper.add_graphics(board, shapes)


@mcp.tool(annotations=SCRIPT)
@tool_result
def run_kicad_script(code: str, timeout: int = 30) -> dict:
    """Execute Python with the KiCad API pre-imported. Use this for anything the curated tools do not cover.

    Available names: `kicad` (live KiCad client), `board` (open board, or None),
    `connection_error` (why they are None, else None), `kipy`, `pcbnew`, and
    `sexpr` for KiCad file parsing.
    Print output is captured; assign to `result` to return a value. Only one
    script runs at a time. The timeout in seconds includes worker startup
    and stops the worker when it expires. A nonpositive timeout expires
    before startup. Committed edits and programs launched by the script
    can outlive the worker.

    Group live edits into one undo step with `with board_commit("message"):` --
    it pushes on success and drops the commit if the block raises. After the
    worker exits, the server tries to discard an open commit on the startup
    board using the worker's IPC client. Close commits you open through a
    separate client or on another board. In kipy 0.7.1 and 0.8.0, KIID takes
    keywords only: `KIID(value="...")`, or reuse `item.id`.
    With KiCad closed, use `pcbnew.LoadBoard(path)` for file-based PCB work.
    To take items off such a board use `board.Delete(item)`, never `board.Remove(item)`:
    a removed item that Python later frees can break pcbnew in the worker.
    The result reports `pcbnew_broken` if that happened.
    For DRC use the run_drc tool: pcbnew.WriteDRCReport segfaults outside the PCB
    editor, so here it raises instead.

    This runs arbitrary local code with your privileges. Do not import kipy.schematic - it is broken in kipy 0.7.1 and KiCad 10 has no schematic API anyway.
    """
    from .sandbox import run_script

    return run_script(code, timeout=timeout)


# --- resources and prompts ---------------------------------------------------


@mcp.resource("kicad://status", name="status", mime_type="application/json",
              description="The KiCad environment: install, live board, routers, ngspice, KiKit, parts providers.")
def status_resource() -> str:
    return json.dumps(kicad_status(), indent=2, default=str)


@mcp.resource("kicad://templates", name="project-templates", mime_type="application/json",
              description="KiCad's project templates, for create_project.")
def templates_resource() -> str:
    return json.dumps(project.list_templates(install()), indent=2)


@mcp.resource("kicad://fab-capabilities", name="fab-capabilities", mime_type="application/json",
              description="Standard manufacturing limits (mm) used by check_dfm, per fab and layer count.")
def capabilities_resource() -> str:
    table = {fab: {str(k): v for k, v in caps.items()} for fab, caps in analysis.CAPABILITIES.items()}
    return json.dumps(table, indent=2)


@mcp.resource("kicad://manufacturing-package", name="manufacturing-package", mime_type="text/markdown",
              description="What export_manufacturing writes, folder by folder.")
def package_resource() -> str:
    return (fab.manufacturing_package.__doc__ or "") + "\n\n" + (export_manufacturing.__doc__ or "")


@mcp.prompt(name="design_review", title="Design review",
            description="Review a KiCad design end to end: ERC, DRC with schematic parity, manufacturability, nets, cost.")
def design_review_prompt(schematic: str, board: str, fab: str = "jlcpcb", boards: int = 10) -> str:
    return (
        f"Review the KiCad design {schematic} / {board} for production at {fab}.\n"
        f"1. run_erc on {schematic}: list every error with its sheet and what to do.\n"
        f"2. run_drc on {board} with schematic_parity=true and refill_zones=true.\n"
        f"3. check_dfm on {board} with fab={fab!r}: what {fab} cannot make.\n"
        f"4. net_lengths on {board}: diff-pair skew, long or narrow power nets (trace_current for their current).\n"
        f"5. price_bom on {schematic} for {boards} boards: missing part numbers, short stock, extended parts.\n"
        "Then give one table of findings ranked by severity (blocks production / should fix / note), "
        "each with where it is and the fix. Do not change the design; ask before fixing."
    )


@mcp.prompt(name="prepare_fabrication", title="Prepare for fabrication",
            description="From a finished board to the files to send: checks, then the full manufacturing package.")
def prepare_fabrication_prompt(board: str, fab: str = "", panel: bool = True) -> str:
    extra = f", fab={fab!r} (adds its BOM and CPL)" if fab else ""
    return (
        f"Prepare {board} for fabrication.\n"
        "1. kicad_status; if the board is open in KiCad with unsaved changes, ask the user to save.\n"
        "2. run_drc with schematic_parity=true. Show every error; fix nothing unasked. A violation the user "
        "says is fine is recorded with accept_drc_violations (with their reason as the note).\n"
        f"3. check_dfm{' with fab=' + repr(fab) if fab else ''}.\n"
        f"4. export_manufacturing on {board}{extra}"
        f"{'' if panel else ', panel=false'}: Gerbers, drill files with map and report, BOM, positions, "
        "assembly drawings, panel when kikit_panel.json is there, schematic PDF, and the zip.\n"
        "5. Report the zip path, the revision, and anything the package step flagged."
    )


@mcp.prompt(name="new_board", title="New board from a description",
            description="Turn a circuit description into a KiCad project: schematic, board, placement, routing.")
def new_board_prompt(description: str, directory: str, name: str = "board") -> str:
    return (
        f"Design this circuit as a KiCad project named {name!r} in {directory}:\n{description}\n\n"
        "1. create_project (a template from list_project_templates if one fits the form factor).\n"
        "2. search_symbols / search_parts to choose real parts (JLCPCB basic parts when possible); "
        "add_symbol_to_schematic with nets; add_hierarchical_sheet for distinct blocks; annotate_schematic.\n"
        "3. assign_lcsc_parts (check proposals, then apply), run_erc until clean.\n"
        "4. set_board_outline, update_board_from_schematic, auto_place_components for a preview, place_footprints, set_net_classes "
        "(trace_current for power widths), add_zone for ground, route_board, fill_zones.\n"
        "5. run_drc with schematic_parity, check_dfm, price_bom. Report what was built and what is left."
    )


@mcp.prompt(name="cost_bom", title="BOM cost and sourcing",
            description="Price a design's BOM and fill missing part numbers.")
def cost_bom_prompt(schematic: str, boards: int = 10) -> str:
    return (
        f"Cost the BOM of {schematic} for {boards} boards.\n"
        f"1. price_bom with boards={boards}.\n"
        "2. For lines without a part number, assign_lcsc_parts (without apply) and show the proposals.\n"
        "3. For short-stock or extended parts, search_parts for alternatives in the same package.\n"
        "Give a table: line, part, unit price, extended, stock, notes; then the total and per-board cost. "
        "Write fields to the schematic only after the user agrees."
    )


@mcp.tool(annotations=ADD)
@tool_result
def create_checkpoint(path: str) -> dict:
    """Snapshot one saved .kicad_pcb, .kicad_sch, .kicad_pro or .kicad_dru beside the file."""
    return checkpoints.save(path)


@mcp.tool(annotations=READ)
@tool_result
def list_checkpoints(path: str) -> dict:
    """List unique saved versions of one file, newest first."""
    return checkpoints.listing(path)


@mcp.tool(annotations=READ)
@tool_result
def compare_checkpoints(path: str, first: str, second: str | None = None) -> dict:
    """Compare two checkpoint IDs or one ID against the saved file."""
    return checkpoints.compare(path, first, second)


@mcp.tool(annotations=EDIT)
@tool_result
def restore_checkpoint(path: str, checkpoint: str) -> dict:
    """Restore one file atomically, snapshotting current bytes first. Close the editor first."""
    return checkpoints.restore(path, checkpoint) | notify.reload_notice(path)


@mcp.tool(annotations=READ)
@tool_result
def verify_manufacturing_package(board: str, path: str, variant: str | None = None) -> dict:
    """Compare single-board CAM in an export_manufacturing ZIP or gerber directory to fresh KiCad output.
    Reports X2 copper order, Excellon holes/slots and job dimensions. Excludes panel and assembly.
    """
    return readback.verify(install(), board, path, variant)


@mcp.tool(annotations=READ)
@tool_result
def auto_place_components(board: str, fixed: list[str] | None = None, grid_mm: float = 1,
                          clearance_mm: float = 0.5, rotate: bool = False,
                          both_sides: bool = False) -> dict:
    """Preview placements with optional quarter turns and two-face SMD balancing on an unrouted saved board. Locks and keepouts respected.
    Check complete and inspect before submitting placements to place_footprints. Run DRC afterwards.
    """
    from . import layout_review as lr
    if rotate or both_sides:
        return lr.oriented(board, fixed or [], grid_mm, clearance_mm, rotate, both_sides)
    return lr.propose(*lr.layout(board), fixed or [], grid_mm, clearance_mm)


@mcp.tool(annotations=READ)
@tool_result
def compare_placement(board: str, placements: list[dict], clearance_mm: float = 0.5) -> dict:
    """Compare saved vs proposed reference,x,y moves by pad half-perimeter wirelength and same-face courtyard conflicts."""
    from . import layout_review as lr
    if not 0 <= clearance_mm < float("inf"):
        raise ToolInputError("Choose a nonnegative clearance.")
    parts, area = lr.layout(board)
    return {"before": lr.metrics(parts, area, [], clearance_mm),
            "after": lr.metrics(parts, area, placements, clearance_mm)}


@mcp.tool(annotations=READ)
@tool_result
def analyze_return_paths(board: str, nets: list[str], reference_layer: str, ground: str = "GND") -> dict:
    """Project straight signal centerlines on another layer's saved ground fill. Reports uncovered spans.
    Does not model vias, plane connectivity or electromagnetic fields.
    """
    from .layout_review import returns
    return returns(board, nets, reference_layer, ground)


@mcp.tool(annotations=READ)
@tool_result
def check_decoupling(board: str, supplies: list[str], ground: str = "GND", max_mm: float = 3) -> dict:
    """Nearest C* pad tied to each U* supply, requiring a ground pad on that capacitor. Straight distance only."""
    from . import layout_review as lr
    with pcb_file._LOCK:
        return lr.decoupling(lr.components(pcb_file.load(board)), supplies, ground, max_mm)


@mcp.tool(annotations=READ)
@tool_result
def check_differential_pairs(board: str, positive: str, negative: str, gap_mm: float,
                             tolerance_mm: float = 0.05, max_skew_mm: float = 0.5) -> dict:
    """Measure planar lengths with segmented arcs, parallel overlap and skew including estimated via spans."""
    from . import layout_review as lr
    return lr.differential(board, positive, negative, gap_mm, tolerance_mm, max_skew_mm)


@mcp.tool(annotations=READ)
@tool_result
def analyze_thermal(board: str, loads: list[dict], ambient_c: float = 25) -> dict:
    """Estimate steady junction C for each {reference, watts, theta_ja, max_c}. Independent lumped models."""
    import math
    refs = {fp["reference"] for fp in pcb_file.footprints(board)}
    rows = []
    for load in loads:
        ref, w, theta, maximum = (load[k] for k in ("reference", "watts", "theta_ja", "max_c"))
        if ref not in refs or w < 0 or theta <= 0 or not all(map(math.isfinite, (w, theta, maximum, ambient_c))):
            raise ToolInputError("Check reference, watts and thermal parameters.")
        temp = ambient_c + w * theta
        rows.append(dict(reference=ref, junction_c=temp, margin_c=maximum-temp, watts=w))
    return {"hottest_first": sorted(rows, key=lambda row: -row["junction_c"])}


@mcp.tool(annotations=READ)
@tool_result
def generate_firmware_pinout(path: str, reference: str, target: str,
                             overrides: dict[str, str] | None = None, variant: str | None = None,
                             blink_net: str | None = None) -> dict:
    """Return arduino/esp32/micropython, stm32/zephyr, cortex_m, avr or pic GPIO aliases and bus peers.
    Map ambiguous package pins with overrides e.g. {"12":"GPIO5"}. Zephyr macros assume active high.
    Supply an exact LED net (e.g. /LED) for a standalone Arduino, ESP32 Arduino or MicroPython
    blink program. Only select a GPIO verified safe to drive.
    """
    result = schematic_pin_map(path, reference, variant)
    if "error" in result:
        return result
    return firmware.generate(result["pins"], target, overrides or {}, blink_net)


@mcp.tool(annotations=READ)
async def search_tools(query: str = "", category: str = "") -> dict:
    """Search active MCP tool names and documentation. Empty query lists categories and tools."""
    groups = {
        "production": "manufacturing gerber dfm bom parts offers lcsc assembly",
        "review": "check analyze review drc erc audit validate verify compare diff thermal impedance length",
        "schematic": "schematic symbol pins pinout label sheet wire annotate",
        "pcb": "board pcb footprint zone track layer rout placement place via copper",
        "project": "project checkpoint import export",
    }
    hits = []
    for tool in await mcp.list_tools():
        terms = tool.name.split("_")
        group = next((g for g, words in groups.items() if any(
            (t == w or (w != "check" and t.startswith(w))) for w in words.split() for t in terms)), "general")
        doc = tool.description or ""
        if category and group != category.lower():
            continue
        if all(word in (tool.name+" "+doc).lower() for word in query.lower().split()):
            hits.append({"name": tool.name, "category": group, "summary": doc.splitlines()[0] if doc else ""})
    return {"categories": [*groups, "general"], "tools": hits}


@mcp.tool(annotations=READ_WEB)
@tool_result
def optimize_bom(lines: list[dict], provider: str = 'lcsc') -> dict:
    """Rank approved offers by in-stock extended cost. Each price_bom row needs offers from search_parts
    with approved=true, matching currency, stock, moq, part_number and price_breaks or unit_price.
    Optional query and package per line fetch additional candidates for review only. No substitutions.
    """
    import math
    results, savings = [], {}
    for line in lines:
        currency, qty = line["currency"], line["quantity"]
        if qty <= 0:
            raise ToolInputError("Positive quantity required.")
        choices = []
        candidates = []
        if line.get("query"):
            candidates = parts.search(line["query"], provider=provider, package=line.get("package"),
                                      in_stock=True)["parts"]
        for offer in line.get("offers", []):
            if offer.get("approved") is not True or offer.get("currency") != currency:
                continue
            buy = max(qty, offer.get("moq") or 1)
            if (offer.get("stock") or 0) < buy:
                continue
            price = offer.get("unit_price")
            if price is None:
                price = parts.unit_price(offer, buy)
            if price is not None and math.isfinite(price) and price >= 0:
                choices.append(dict(part_number=offer["part_number"], buy=buy, extended=round(price*buy, 4)))
        choices.sort(key=lambda c: c["extended"])
        baseline = line.get("extended")
        saving = max(0, baseline-choices[0]["extended"]) if choices and baseline is not None else 0
        savings[currency] = round(savings.get(currency, 0)+saving, 4)
        results.append(dict(references=line["references"], currency=currency, ranked=choices, saving=saving,
                            needs_review=candidates))
    return {"lines": results, "potential_savings": savings}


@mcp.tool(annotations=OUTPUT)
@tool_result
def design_review(board: str, schematic: str | None = None, fab: str = "jlcpcb",
                  supplies: list[str] | None = None, path: str | None = None) -> dict:
    """Collect saved PCB DRC, outline, placement, DFM and optional ERC, decoupling and CAM ZIP (path)."""
    reports = {"drc": run_drc(board, schematic_parity=bool(schematic)), "dfm": check_dfm(board, fab),
               "outline": validate_board_outline(board), "placement": compare_placement(board, [])}
    if schematic:
        reports["erc"] = run_erc(schematic)
    if supplies:
        reports["decoupling"] = check_decoupling(board, supplies)
    if path:
        reports["cam"] = verify_manufacturing_package(board, path)
    return {"reports": reports, "execution_errors": [name for name, result in reports.items() if "error" in result]}


from . import advanced

advanced.register(sys.modules[__name__])


def apply_access(transport: str, roots: list[str] | None = None, allow_script: bool | None = None,
                 *, require_live_placement: bool = False, trust_project_code: bool = False) -> None:
    """Apply the access settings before serving requests."""
    policy = access.configure(transport, roots, allow_script, require_live_placement=require_live_placement,
                              trust_project_code=trust_project_code)
    if not policy.script:
        mcp.remove_tool("run_kicad_script")


def main() -> None:
    # A native crash in pcbnew kills the process without a Python traceback, and
    # pcbnew's stripped frames make the core dump hard to read. faulthandler puts
    # the Python stack of every thread on stderr, i.e. in the MCP server log.
    faulthandler.enable(all_threads=True)
    from . import transport  # noqa: PLC0415
    opts = transport.parse(sys.argv[1:])
    apply_access(opts.transport, opts.roots, opts.allow_script,
                 require_live_placement=opts.require_live_placement,
                 trust_project_code=opts.trust_project_code)
    public = mcp
    if opts.compact:
        import asyncio
        from . import compact
        public = asyncio.run(compact.build(mcp, kicad_status, run_kicad_script))
    transport.serve(public, opts)
    # After a pcbnew plot the interpreter never finishes exiting (KiCad 10.0.8,
    # native threads left behind), which leaves orphan server processes.
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":  # pragma: no cover
    main()
