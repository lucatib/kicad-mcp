"""The board of a board model: outline, parts where the photos show them, and the tracks that were followed.

It is a drawing of what was read, not a design to manufacture: tracks nobody could follow are missing
and stay as unrouted connections.
"""
from __future__ import annotations

from pathlib import Path

from . import board_cycle, board_edit, board_model, board_pads, copper
from .errors import ToolInputError
from .footprints import FootprintIndex
from .editor import SchematicEditor

TRACK_MM, VIA_MM, DRILL_MM = .2, .6, .3
X0, Y0 = 50.0, 50.0       # where the board's corner lies on KiCad's sheet
LIBRARY = "from_photos"


def _straight(way: list, off: float = .06) -> list:
    """The points of a path a line through the others would miss."""
    if len(way) < 3:
        return way
    (ax, ay), (bx, by) = way[0], way[-1]
    long = ((bx - ax) ** 2 + (by - ay) ** 2) ** .5 or 1e-9
    aside = [abs((bx - ax) * (y - ay) - (by - ay) * (x - ax)) / long for x, y in way]
    i = max(range(len(way)), key=aside.__getitem__)
    return [way[0], way[-1]] if aside[i] <= off else _straight(way[:i + 1], off)[:-1] + _straight(way[i:], off)


def _footprints(install, folder: Path, model: dict) -> tuple[dict[str, str], dict[str, dict], list[str]]:
    """Each part's footprint: KiCad's when the package is known, else one of the pads seen."""
    index = FootprintIndex(install)
    pins: dict = {}
    for p in model["pins"]:
        if p.get("position_mm"):
            pins.setdefault(p["ref"], []).append(p)
    names, placed, missing = {}, {}, []
    for part in model["parts"]:
        ref, at = part["ref"], part.get("position_mm")
        lib = board_pads.footprint_of(part.get("package") or "")
        side = part.get("side") or "front"
        if lib and at and index.exists(lib):
            names[ref] = lib
        elif pins.get(ref):
            at = pins[ref][0]["position_mm"]
            through = (part.get("package") or "").upper() == "THT"
            mirror = -1 if side == "back" else 1
            pads = [{"number": p["pin"], "x": round(mirror * (p["position_mm"][0] - at[0]), 3), "y": round(p["position_mm"][1] - at[1], 3),
                     "size": p.get("size_mm") or [1.5, 1.5], "drill": .8 if through else 0, "shape": "circle" if through else "rect"}
                    for p in pins[ref]]
            board_edit.create_footprint(install, folder, LIBRARY, ref, pads)
            names[ref] = f"{LIBRARY}:{ref}"
        else:
            missing.append(ref)
            continue
        placed[ref] = {"reference": ref, "x": X0 + at[0], "y": Y0 + at[1], "side": side,
                       "angle": (part.get("rotation") or 0) if names[ref] == lib else 0}
    return names, placed, missing


def generate(install, path: str, schematic: str) -> dict:
    model = board_model._open(path)[1]
    sheet = Path(schematic).expanduser().resolve()
    if not sheet.is_file() or not (sheet.parent / "board_report.json").is_file():
        raise ToolInputError(f"{sheet} is not a schematic made by generate_schematic_from_model.",
                             remedy="Draw the schematic first, and pass its .kicad_sch.")
    board = sheet.with_suffix(".kicad_pcb")
    if board.exists():
        raise ToolInputError(f"{board.name} exists already.", remedy="Draw the schematic again into an empty folder, so that nothing is lost.")
    outline = model.get("board", {}).get("outline_mm")
    if not outline:
        raise ToolInputError("The model does not say how large the board is.", remedy="Set board.outline_mm with update_board_model.")
    names, placed, missing = _footprints(install, sheet.parent, model)
    if not names:
        raise ToolInputError("No part of the model has a place and a footprint.", remedy="Go through next_board_step first.")
    editor = SchematicEditor.load(str(sheet))
    index = FootprintIndex(install, sheet.parent)
    for ref, lib in names.items():
        editor.set_fields(ref, {"Footprint": lib}, footprints=index)
    editor.save()
    update = board_edit.update_from_schematic(install, sheet, board)
    there = {*update.get("added", [])} or set(placed)
    board_edit.place_footprints(board, [p for r, p in placed.items() if r in there])
    board_edit.set_outline(board, X0, Y0, *outline)
    tracks, vias, alone = _copper(path, model, board)
    if tracks or vias:
        copper.add_tracks_vias(board, tracks, vias)
    return {"saved": True, "board": str(board), "placed": len(placed), "tracks": len(tracks), "vias": len(vias),
            "without_footprint": missing + [r for r in update.get("without_footprint", []) if r not in missing],
            "unresolved": update.get("unresolved", []), "tracks_without_a_net": alone,
            "limits": ["Drawn from photos: tracks nobody could follow are missing and show as unrouted.",
                       "Track width, holes and copper pours are not measured. Do not manufacture it as it is."]}


def _copper(path: str, model: dict, board: Path) -> tuple[list[dict], list[dict], int]:
    """The tracks followed, on the nets their pins gave them."""
    from . import pcb_file  # noqa: PLC0415
    state = board_cycle._load(path)
    if not state.get("edges"):
        return [], [], 0
    with pcb_file._LOCK:
        pads = {f"{f.GetReference()}.{p.GetNumber()}": p.GetNetname() for f in pcb_file.load(board).GetFootprints() for p in f.Pads()}
    turn = state.get("turn")
    tracks, vias, alone = [], [], 0
    for net in board_cycle._nets(state):
        name = next((pads[p] for p in net["pins"] if pads.get(p)), None)
        if name is None:
            alone += 1
        members = {*net["pins"], *net["vias"]}
        for e in state["edges"]:
            if e["a"] in members and not e.get("presumed"):
                way = e["way"]
                if e["face"] == "back" and turn:
                    way = [[m[0] * x + m[1] * y + m[2] for m in turn] for x, y in way]
                tracks.append({"net": name or "", "layer": "F.Cu" if e["face"] == "front" else "B.Cu", "width": TRACK_MM,
                               "points": [[round(X0 + x, 3), round(Y0 + y, 3)] for x, y in _straight(way)]})
        vias += [{"net": name or "", "x": round(X0 + state["vias"][v][0], 3), "y": round(Y0 + state["vias"][v][1], 3),
                  "diameter": VIA_MM, "drill": DRILL_MM} for v in net["vias"]]
    return tracks, vias, alone
