"""Read the board open in KiCad over the IPC API (kipy).

The live counterpart of pcb_file: each function takes a kipy Board and returns
the same dicts pcb_file builds from a saved .kicad_pcb.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from . import pcb_common, units
from .errors import ToolInputError


def _ref(fp) -> str:
    return fp.reference_field.text.value if hasattr(fp, "reference_field") else ""


def _val(fp) -> str:
    return fp.value_field.text.value if hasattr(fp, "value_field") else ""


def summary(board) -> dict:
    counts = {
        "footprints": len(board.get_footprints()),
        "tracks": len(board.get_tracks()),
        "vias": len(board.get_vias()),
        "zones": len(board.get_zones()),
        "pads": len(board.get_pads()),
        "shapes": len(board.get_shapes()),
        "text": len(board.get_text()),
        "nets": len(board.get_nets()),
    }
    out: dict[str, Any] = {
        "name": getattr(board, "name", None),
        "copper_layers": board.get_copper_layer_count(),
        "counts": counts,
    }
    try:
        tb = board.get_title_block_info()
        out["title_block"] = {
            "title": tb.title, "date": tb.date, "revision": tb.revision,
            "company": tb.company,
        }
    except Exception:  # noqa: BLE001 - optional metadata
        pass
    try:
        out["origin"] = units.point_to_mm(board.get_origin())
    except Exception:  # noqa: BLE001
        pass
    return out


def _footprint_row(board, fp) -> dict:
    return {
        "reference": _ref(fp),
        "value": _val(fp),
        "library_id": str(getattr(fp, "definition", None) and fp.definition.id or ""),
        "position": units.point_to_mm(fp.position),
        "rotation": units.angle_to_deg(getattr(fp, "orientation", None)),
        "layer": board.get_layer_name(fp.layer) if hasattr(fp, "layer") else None,
    }


def footprints(board) -> list[dict]:
    return [_footprint_row(board, fp) for fp in board.get_footprints()]


_PAD_TYPES = {"PT_SMD": "SMD", "PT_PTH": "PTH", "PT_NPTH": "NPTH",
              "PT_EDGE_CONNECTOR": "Connector"}
_PAD_SHAPES = {"PSS_CIRCLE": "circle", "PSS_RECTANGLE": "rectangle", "PSS_OVAL": "oval",
               "PSS_TRAPEZOID": "trapezoid", "PSS_ROUNDRECT": "roundrect",
               "PSS_CHAMFEREDRECT": "chamfered_rect", "PSS_CUSTOM": "custom"}
_DRILL_SHAPES = {"DS_CIRCLE": "circle", "DS_OBLONG": "oblong"}


def _enum(enum_type, value, names: dict, default: str) -> str:
    try:
        return names.get(enum_type.Name(value), default)
    except ValueError:
        return default


def _size(v) -> dict:
    return {"x": units.nm_to_mm(v.x), "y": units.nm_to_mm(v.y)}


def pad_row(pad) -> dict:
    """One pad as pcb_file.pad_row builds it: type, copper shape, size, drill."""
    from kipy.proto.board import board_types_pb2 as bt  # noqa: PLC0415 - optional dep

    stack = pad.padstack
    copper = stack.copper_layers[0] if stack.copper_layers else None
    diameter = stack.drill.diameter
    return {
        "number": getattr(pad, "number", ""),
        "net": getattr(getattr(pad, "net", None), "name", ""),
        "position": units.point_to_mm(getattr(pad, "position", None)),
        "type": _enum(bt.PadType, pad.pad_type, _PAD_TYPES, "Unknown"),
        "shape": _enum(bt.PadStackShape, copper.shape, _PAD_SHAPES, "unknown") if copper else None,
        "size_mm": _size(copper.size) if copper else None,
        "drill": None if not (diameter.x or diameter.y) else {
            "shape": _enum(bt.DrillShape, stack.drill.shape, _DRILL_SHAPES, "unknown"),
            "size_mm": _size(diameter),
        },
    }


def model_row(model) -> dict:
    """A 3D model.

    The API reuses Vector3D (fields named *_nm) for scale, rotation and offset
    alike and documents scale as a factor and rotation in degrees, i.e. raw
    values; the offset is packed the same way, so it is FP_3DMODEL's mm.
    """
    def xyz(v, conv):
        return {"x": conv(v.x), "y": conv(v.y), "z": conv(v.z)}

    return {
        "filename": model.filename,
        "offset_mm": xyz(model.offset, lambda d: round(d, 6)),
        "rotation_deg": xyz(model.rotation, lambda a: round(a, 4)),
        "scale": xyz(model.scale, lambda s: round(s, 6)),
        "visible": bool(model.visible),
    }


def footprint(board, reference: str, include_shapes: bool = False) -> dict | None:
    for fp in board.get_footprints():
        if _ref(fp).lower() != reference.lower():
            continue
        definition = fp.definition
        pads = [pad_row(pad) for pad in definition.pads]
        out = {**_footprint_row(board, fp), "pad_count": len(pads), "pads": pads[:200],
               "models": [model_row(m) for m in definition.models]}
        if include_shapes:
            grouped: dict[str, list] = {}
            for s in definition.shapes:
                row = shape_row(board, s)
                grouped.setdefault(row["layer"], []).append(row)
            out["shapes"] = grouped
        return out
    return None


def nets(board) -> list[dict]:
    return [{"name": n.name, "code": getattr(n, "code", None)} for n in board.get_nets()]


def layers(board) -> dict:
    enabled = list(board.get_enabled_layers())
    visible = set(board.get_visible_layers())
    active = board.get_active_layer()
    return {
        "copper_layer_count": board.get_copper_layer_count(),
        "active_layer": board.get_layer_name(active),
        "layers": [
            {
                "name": board.get_layer_name(layer),
                "visible": layer in visible,
                "active": layer == active,
            }
            for layer in enabled
        ],
    }


def stackup(board) -> dict:
    stack = board.get_stackup()
    out = []
    for layer in getattr(stack, "layers", []):
        out.append({
            "name": getattr(layer, "user_name", "") or board.get_layer_name(layer.layer),
            "type": str(getattr(layer, "type", "")),
            "material": getattr(layer, "material_name", ""),
            "thickness_mm": units.nm_to_mm(getattr(layer, "thickness", None)),
            "dielectric": getattr(layer, "dielectric", None),
            "enabled": getattr(layer, "enabled", None),
        })
    return {"layer_count": len(out), "layers": out}


def tracks_vias(board) -> list[dict]:
    items: list[dict] = []
    for track in board.get_tracks():
        items.append({
            "kind": type(track).__name__,
            "net": getattr(getattr(track, "net", None), "name", ""),
            "start": units.point_to_mm(getattr(track, "start", None)),
            "end": units.point_to_mm(getattr(track, "end", None)),
            "width_mm": units.nm_to_mm(getattr(track, "width", None)),
        })
    for via in board.get_vias():
        items.append({
            "kind": "Via",
            "net": getattr(getattr(via, "net", None), "name", ""),
            "position": units.point_to_mm(getattr(via, "position", None)),
        })
    return items


#: Points listed per polygon; the count is always given in full.
POLY_POINT_CAP = 200


def _value(v):
    """kipy exposes some geometry as methods (Arc.center(), Circle.radius())."""
    return v() if callable(v) else v


def shape_row(board, shape, footprint: str | None = None) -> dict:
    """One kipy BoardShape as the dict pcb_file.shape_row builds from pcbnew."""
    kind = type(shape).__name__.removeprefix("Board")
    pt = units.point_to_mm
    row: dict[str, Any] = {
        "uuid": str(shape.id.value),
        "layer": board.get_layer_name(shape.layer),
        "type": kind,
        "width_mm": units.nm_to_mm(shape.attributes.stroke.width),
        "filled": bool(shape.attributes.fill.filled),
    }
    if footprint is not None:
        row["footprint"] = footprint
    if kind == "Segment":
        row.update(start=pt(shape.start), end=pt(shape.end))
    elif kind == "Arc":
        row.update(start=pt(shape.start), mid=pt(shape.mid), end=pt(shape.end),
                   center=pt(_value(shape.center)),
                   radius_mm=units.nm_to_mm(_value(shape.radius)))
    elif kind == "Circle":
        row.update(center=pt(shape.center), radius_mm=units.nm_to_mm(_value(shape.radius)))
    elif kind == "Rectangle":
        row.update(top_left=pt(shape.top_left), bottom_right=pt(shape.bottom_right))
    elif kind == "Polygon":
        points = []
        holes = 0
        for poly in shape.polygons:
            holes += len(poly.holes)
            points.extend(pt(n.point if n.has_point else n.arc.start)
                          for n in poly.outline.nodes)
        row.update(outline_count=len(shape.polygons), hole_count=holes,
                   point_count=len(points), points=points[:POLY_POINT_CAP])
    elif kind == "Bezier":
        row.update(start=pt(shape.start), control1=pt(shape.control1),
                   control2=pt(shape.control2), end=pt(shape.end))
    return row


def shapes(board, include_footprints: bool = False, layer: str | None = None) -> list[dict]:
    """Shapes on layers matching `layer` by the board's name or the standard one."""
    from kipy.util.board_layer import canonical_name  # noqa: PLC0415 - optional dep

    names: dict[int, bool] = {}

    def wanted(shape) -> bool:
        if shape.layer not in names:
            names[shape.layer] = (
                pcb_common.layer_matches(board.get_layer_name(shape.layer), layer)
                or pcb_common.layer_matches(canonical_name(shape.layer), layer)
            )
        return names[shape.layer]

    rows = [shape_row(board, s) for s in board.get_shapes() if wanted(s)]
    if include_footprints:
        for fp in board.get_footprints():
            ref = _ref(fp)
            rows.extend(shape_row(board, s, ref) for s in fp.definition.shapes if wanted(s))
    return rows


def zones(board) -> list[dict]:
    return [
        {
            "name": getattr(zone, "name", ""),
            "net": getattr(getattr(zone, "net", None), "name", ""),
            "filled": getattr(zone, "filled", None),
        }
        for zone in board.get_zones()
    ]


# --- edits -----------------------------------------------------------------
# The editing counterparts of board_edit's file functions, for the board open
# in KiCad: each call is one undo step there.


def _varint(n: int) -> bytes:
    out = b""
    while True:
        byte, n = n & 0x7F, n >> 7
        out += bytes([byte | (0x80 if n else 0)])
        if not n:
            return out


def begin_commit(board):
    """Open a commit on `board` that names its document.

    KiCad 10 refuses a BeginCommit without a document when more than one
    editor is open (the schematic beside the PCB, say): "BeginCommit without a
    document specified is not allowed when multiple editors are open". kipy's
    BeginCommit message predates that field and Board.begin_commit sends it
    empty, so the header (field 1, an ItemHeader carrying the document) is
    added here as raw bytes, which protobuf keeps and sends along.
    """
    if not (hasattr(board, "_doc") and hasattr(board, "_kicad")):
        return board.begin_commit()  # not a kipy Board (a stand-in): use its own
    from kipy.board import Commit
    from kipy.proto.common.commands.editor_commands_pb2 import BeginCommit, BeginCommitResponse
    from kipy.proto.common.types import base_types_pb2

    header = base_types_pb2.ItemHeader()
    header.document.CopyFrom(board._doc)
    payload = header.SerializeToString()
    command = BeginCommit()
    command.ParseFromString(bytes([(1 << 3) | 2]) + _varint(len(payload)) + payload)
    return Commit(board._kicad.send(command, BeginCommitResponse).id)


def end_commit(board, commit, message: str = "", drop: bool = False) -> None:
    """Push (or with `drop`, cancel) a commit, naming its document.

    EndCommit has the same rule as BeginCommit: with more than one editor open
    KiCad 10 answers "EndCommit without a document specified is not allowed
    when multiple editors are open", and the commit stays open. kipy 0.8's
    EndCommit declares id, action and message only; the header is field 4
    (an ItemHeader, as kicad-python 0.9 declares it), added as raw bytes.
    """
    if not (hasattr(board, "_doc") and hasattr(board, "_kicad")):
        if drop:  # not a kipy Board (a stand-in): use its own
            board.drop_commit(commit)
        else:
            board.push_commit(commit, message)
        return
    from kipy.proto.common.commands.editor_commands_pb2 import (
        CommitAction, EndCommit, EndCommitResponse)
    from kipy.proto.common.types import base_types_pb2

    command = EndCommit()
    command.id.CopyFrom(commit.id)
    command.action = CommitAction.CMA_DROP if drop else CommitAction.CMA_COMMIT
    if not drop:
        command.message = message
    header = base_types_pb2.ItemHeader()
    header.document.CopyFrom(board._doc)
    payload = header.SerializeToString()
    raw = command.SerializeToString() + bytes([(4 << 3) | 2]) + _varint(len(payload)) + payload
    command = EndCommit()
    command.ParseFromString(raw)
    board._kicad.send(command, EndCommitResponse)


def _commit(board, message: str, change) -> None:
    commit = begin_commit(board)
    try:
        change()
    except BaseException:
        end_commit(board, commit, drop=True)
        raise
    end_commit(board, commit, message)


def _create(board, items: list, labels: list[str]) -> None:
    """Create `items` on `board`, raising if KiCad refuses any of them.

    KiCad answers CreateItems with IRS_OK even then: a refusal is only in that
    item's status, and the item comes back as it was sent. kipy's
    Board.create_items drops the statuses, so the command is sent from here.
    Call inside a commit, so that raising takes back the items KiCad did take.
    `labels` names each item for the error.
    """
    if not (hasattr(board, "_doc") and hasattr(board, "_kicad")):
        board.create_items(items)  # not a kipy Board (a stand-in): use its own
        return
    from kipy.proto.common.commands.editor_commands_pb2 import (
        CreateItems, CreateItemsResponse, ItemStatusCode)
    from kipy.util import pack_any

    command = CreateItems()
    command.header.document.CopyFrom(board._doc)
    command.items.extend([pack_any(item.proto) for item in items])
    results = board._kicad.send(command, CreateItemsResponse).created_items

    refused = [f"{label}: {r.status.error_message or ItemStatusCode.Name(r.status.code)}"
               for label, r in zip(labels, results) if r.status.code != ItemStatusCode.ISC_OK]
    if len(results) != len(items):
        refused.append(f"KiCad answered for {len(results)} of {len(items)} items")
    if refused:
        more = f" (and {len(refused) - 5} more)" if len(refused) > 5 else ""
        raise ToolInputError(
            "KiCad did not create everything, so nothing was changed. " + "; ".join(refused[:5]) + more,
            remedy="Check that each layer is enabled on the open board (list_layers), then try again.",
        )


def _layer(name: str):
    from kipy.proto.board.board_types_pb2 import BoardLayer
    return BoardLayer.Value("BL_" + name.replace(".", "_"))


def file_path(board) -> str | None:
    """Where the open board is saved, or None when that cannot be told."""
    try:
        import os
        return os.path.join(board.get_project().path, board.name)
    except Exception:  # noqa: BLE001 - older KiCad without project info
        return None


def saved_path(board) -> Path | None:
    """Resolve the editor's own PCB filename to an existing board file."""
    # The document descriptor has a basename and the project directory.
    # Save As can leave that directory different from the board's directory.
    path = Path(board.expand_text_variables("${FILEPATH}") or "")
    if not path.is_absolute():
        return None
    try:
        path = path.resolve(strict=True)
        if path.suffix.lower() == ".kicad_pcb" and path.is_file():
            return path
    except (OSError, RuntimeError, ValueError):
        pass
    return None


def apply_route(board, removed: list[str], tracks: list[tuple], vias: list[tuple],
                message: str = "Autoroute", *, snapshot: str | None = None) -> None:
    """Take up the tracks with ids in `removed`, lay `tracks` (net, layer name,
    x1, y1, x2, y2, width) and `vias` (net, x, y, diameter, drill), in mm.

    Autoroute can supply the board text captured before planning to detect
    changes to pads, obstacles, or copper outside the removal list.
    """
    from kipy.board_types import Track, Via
    from kipy.geometry import Vector2

    nets = {n.name: n for n in board.get_nets()}
    gone = set(removed)
    new, labels = [], []
    for i, (net, layer, x1, y1, x2, y2, width) in enumerate(tracks, 1):
        labels.append(f"track segment {i} on {layer}")
        t = Track()
        t.start, t.end = Vector2.from_xy_mm(x1, y1), Vector2.from_xy_mm(x2, y2)
        t.width = units.mm_to_nm(width)
        t.layer = _layer(layer)
        if net:
            t.net = nets[net]
        new.append(t)
    for i, (net, x, y, diameter, drill) in enumerate(vias, 1):
        labels.append(f"via {i} at ({x:g}, {y:g})")
        v = Via()
        v.position = Vector2.from_xy_mm(x, y)
        v.diameter, v.drill_diameter = units.mm_to_nm(diameter), units.mm_to_nm(drill)
        if net:
            v.net = nets[net]
        new.append(v)

    def change():
        if snapshot is not None and board.get_as_string() != snapshot:
            raise ToolInputError(
                "The open PCB changed while the route was being planned.",
                remedy="Review the open board and run the router again.",
            )
        if gone:
            old = [t for t in [*board.get_tracks(), *board.get_vias()] if t.id.value in gone]
            if {t.id.value for t in old} != gone or any(t.locked for t in old):
                raise ToolInputError(
                    "The open board's routing changed or was locked while the route was being planned.",
                    remedy="Review the open board and run the router again.",
                )
            board.remove_items(old)
        if new:
            _create(board, new, labels)
    _commit(board, message, change)


def unroute(board, nets: list[str] | None = None) -> int:
    """Remove the tracks and vias of the nets matching `nets`, or all; returns how many."""
    import fnmatch
    items = [t for t in list(board.get_tracks()) + list(board.get_vias())
             if nets is None or any(fnmatch.fnmatchcase(t.net.name, n) for n in nets)]
    if items:
        _commit(board, "Unroute", lambda: board.remove_items(items))
    return len(items)


def _pad_points(fp) -> dict[str, tuple[int, int, str]]:
    return {f"{i}:{p.number}": (p.position.x, p.position.y, p.net.name)
            for i, p in enumerate(fp.definition.pads)}


def set_orientation(fp, degrees: float) -> None:
    """Turn a kipy FootprintInstance to `degrees`, keeping all its items.

    kipy's orientation setter rebuilds the footprint's items from the kinds it
    knows how to rotate (fields, pads, texts, zones, shapes) and silently drops
    the rest -- the 3D models among them -- so a turned footprint lost its 3D
    model in KiCad. Models are stored relative to the footprint and need no
    turning, so the items the setter drops are put back unchanged.
    """
    from kipy.board_types import BoardShape, BoardText, Field, Pad, Zone
    from kipy.geometry import Angle

    turned = (Field, Pad, BoardText, Zone, BoardShape)
    others = [item for item in fp.definition.items if not isinstance(item, turned)]
    fp.orientation = Angle.from_degrees(float(degrees))
    if others:
        fp.definition.items = list(fp.definition.items) + others


def _placement_pose(ref, spec):
    """Convert the entire batch before opening even a temporary commit."""
    from math import isfinite

    from kipy.geometry import Vector2

    def number(key):
        if isinstance(spec[key], bool):
            raise ValueError
        value = float(spec[key])
        if not isfinite(value):
            raise ValueError
        return value

    try:
        angle = number("angle") if "angle" in spec else None
        position = Vector2.from_xy_mm(number("x"), number("y")) if "x" in spec or "y" in spec else None
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise ToolInputError(f"{ref}: invalid placement coordinates or angle.",
                             remedy="Use finite numbers for x and y together in mm, and angle in degrees.") from exc
    return position, angle


def _placement_plan(board, placements):
    """Resolve references before editing. A second row must not update a flipped item."""
    from kipy.proto.board.board_types_pb2 import BoardLayer

    found = {_ref(fp): fp for fp in board.get_footprints()}
    plan = []
    seen, flips = set(), set()
    for spec in placements:
        ref = spec["reference"]
        fp = found.get(ref) or next((f for r, f in found.items() if r.lower() == str(ref).lower()), None)
        if fp is None:
            raise ValueError(f"No footprint {ref!r} on the board.")
        ref = _ref(fp)
        side = spec.get("side")
        flip = side is not None and (side == "back") != (fp.layer == BoardLayer.BL_B_Cu)
        if ref in seen and (flip or ref in flips):
            raise ToolInputError(f"{ref}: a live flip cannot share a batch with another edit to that footprint.",
                                 remedy="Combine its side, position and angle in one placement.")
        seen.add(ref)
        if flip:
            flips.add(ref)
        position, angle = _placement_pose(ref, spec)
        plan.append((fp, side if flip else None, position, angle))

    if flips and not callable(getattr(board, "flip_items", None)):
        raise ToolInputError("Live flips are unavailable.",
                             remedy="Use kicad-python 0.8 or later with a KiCad version supporting flips.")

    return plan


def _footprint_state(fp):
    """Independent snapshot for the gap between the temporary and final commits."""
    from copy import deepcopy

    state = deepcopy(fp.proto)
    # Dropping a flip in KiCad 10.0.9 can reorder definition items and
    # regenerate the four built-in fields' text IDs. Keep their contents
    # and geometry, as well as every pad and graphic including its ID.
    for field in (state.reference_field, state.value_field, state.datasheet_field, state.description_field):
        field.text.ClearField("id")
    state.definition.items.sort(key=lambda item: item.SerializeToString(deterministic=True))
    return state


def _check_placement_state(board, originals):
    current = {fp.id.value: fp for fp in board.get_footprints()}
    for uid, (ref, original) in originals.items():
        if uid not in current or _footprint_state(current[uid]) != original:
            raise ToolInputError(
                f"{ref}: footprint changed or disappeared while preparing the flip.",
                remedy="Check the actual layer in KiCad, refresh list_footprints and retry with the current placement.")


def _flip(board, fp):
    layer = fp.layer
    flipped = board.flip_items([fp])
    if not flipped or flipped[0].layer == layer:
        raise ToolInputError(f"KiCad could not flip {_ref(fp)}.",
                             remedy="Check the footprint and its side in the PCB editor.")
    return flipped[0]


def place(board, placements: list[dict], drag_tracks: bool = False) -> tuple[list[dict], int]:
    """Move, turn and flip footprints: see board_edit.place_footprints. Returns the
    rows and how many tracks were dragged."""
    from kipy.proto.board.board_types_pb2 import BoardLayer

    plan = _placement_plan(board, placements)
    # KiCad 10.0.9 applies flips immediately but queues updates. Mixing both
    # on one footprint leaves it flipped after Undo or drop, in either order.
    # For a combined edit let KiCad mirror the geometry in a scratch commit,
    # then submit that geometry with the final pose as a single update.
    combined = [fp for fp, side, position, angle in plan
                if side and (position is not None or angle is not None)]
    prepared = {}
    originals = {}
    if combined:
        # update_items replaces whole objects by UUID, including ordinary moves.
        originals = {fp.id.value: (_ref(fp), _footprint_state(fp)) for fp, *_ in plan}
        commit = begin_commit(board)
        try:
            for fp in combined:
                # kipy also mutates the argument, so capture the original pads first.
                before = _pad_points(fp)
                prepared[_ref(fp)] = before, _flip(board, fp)
        finally:
            end_commit(board, commit, drop=True)

    rows, moves = [], []

    def change():
        if originals:
            _check_placement_state(board, originals)
        for fp, side, position, angle in plan:
            ref = _ref(fp)
            if ref in prepared:
                before, fp = prepared[ref]
            else:
                before = _pad_points(fp)
            if side and ref not in prepared:
                fp = _flip(board, fp)
            else:
                if angle is not None:
                    set_orientation(fp, angle)
                if position is not None:
                    fp.position = position
                fp = board.update_items([fp])[0]
                if side and (fp.layer == BoardLayer.BL_B_Cu) != (side == "back"):
                    raise ToolInputError(f"KiCad did not apply the requested side for {ref}.",
                                         remedy="Check the footprint and its side in the PCB editor.")
            moves.append((before, _pad_points(fp)))
            rows.append({"reference": _ref(fp), **units.point_to_mm(fp.position),
                         "angle": units.angle_to_deg(fp.orientation),
                         "side": "back" if fp.layer == BoardLayer.BL_B_Cu else "front"})
        if drag_tracks:
            dragged.append(_drag(board, moves))

    dragged: list[int] = []
    _commit(board, "Place footprints", change)
    return rows, sum(dragged)


def _drag(board, moves) -> int:
    """Bring track ends that sat on a moved pad to where the pad is now."""
    from kipy.geometry import Vector2
    shift = {}
    for before, after in moves:
        for key, (x, y, net) in before.items():
            if key in after:
                shift[(x, y, net)] = after[key][:2]
    changed = []
    for t in board.get_tracks():
        hit = False
        for end in ("start", "end"):
            p = getattr(t, end)
            to = shift.get((p.x, p.y, t.net.name))
            if to is not None and to != (p.x, p.y):
                setattr(t, end, Vector2.from_xy(*to))
                hit = True
        if hit:
            changed.append(t)
    if changed:
        board.update_items(changed)
    return len(changed)


def extend_board(board, moves: dict[str, float], zone_margin: float = 1.0, refill: bool = True) -> dict:
    """board_edit.extend_board on the board open in KiCad, as one undo step."""
    from kipy.board_types import BoardPolygon, BoardRectangle, BoardSegment
    from kipy.geometry import Vector2

    from . import board_edit
    from .errors import ToolInputError

    edge = _layer("Edge.Cuts")
    edges = [s for s in board.get_shapes() if s.layer == edge]
    straight = [s for s in edges if isinstance(s, (BoardSegment, BoardRectangle, BoardPolygon))]
    if not straight:
        raise ToolInputError("The board has no outline on Edge.Cuts.",
                             remedy="Draw one first, e.g. with set_board_outline.")

    def points(s):
        if isinstance(s, BoardSegment):
            return [s.start, s.end]
        if isinstance(s, BoardRectangle):
            return [s.top_left, s.bottom_right]
        return [n.point for p in s.polygons for n in p.outline.nodes]

    xs = [units.nm_to_mm(p.x) for s in straight for p in points(s)]
    ys = [units.nm_to_mm(p.y) for s in straight for p in points(s)]
    box = (min(xs), min(ys), max(xs), max(ys))
    board_edit.check_extension(box, moves)

    def mv(p, b=box, m=moves):
        x, y = board_edit.move_point(units.nm_to_mm(p.x), units.nm_to_mm(p.y), b, m)
        return Vector2.from_xy_mm(x, y)

    def same(a, b):
        return a.x == b.x and a.y == b.y

    changed = []
    for s in edges:
        if isinstance(s, BoardSegment):
            a, b = mv(s.start), mv(s.end)
            if not (same(a, s.start) and same(b, s.end)):
                s.start, s.end = a, b
                changed.append(s)
        elif isinstance(s, BoardRectangle):
            a, b = mv(s.top_left), mv(s.bottom_right)
            if not (same(a, s.top_left) and same(b, s.bottom_right)):
                s.top_left, s.bottom_right = a, b
                changed.append(s)
        elif isinstance(s, BoardPolygon):
            touched = False
            polys = s.polygons
            for p in polys:
                for n in p.outline.nodes:
                    w = mv(n.point)
                    if not same(w, n.point):
                        n.point = w
                        touched = True
            if touched:
                s.polygons = polys
                changed.append(s)
        else:
            bb = s.bounding_box()
            sb = (units.nm_to_mm(bb.pos.x), units.nm_to_mm(bb.pos.y),
                  units.nm_to_mm(bb.pos.x + bb.size.x), units.nm_to_mm(bb.pos.y + bb.size.y))
            w = units.nm_to_mm(s.attributes.stroke.width) / 2
            near = {"left": sb[0] + w - box[0], "right": box[2] - sb[2] + w,
                    "top": sb[1] + w - box[1], "bottom": box[3] - sb[3] + w}
            if any(moves[k] and near[k] <= board_edit.EDGE_TOL for k in near):
                raise ToolInputError(
                    "A curved shape on Edge.Cuts touches a side that moves (rounded corner?).",
                    remedy="extend_board moves straight sides only: redraw the outline with "
                           "set_board_outline (it takes corner_radius) at the new size instead.")

    zones, zone_rows = [], []
    for z in board.get_zones():
        nodes = [n for n in z.outline.outline.nodes]
        if not nodes:
            continue
        zx = [units.nm_to_mm(n.point.x) for n in nodes]
        zy = [units.nm_to_mm(n.point.y) for n in nodes]
        zbox = (min(zx), min(zy), max(zx), max(zy))
        zm = board_edit.zone_moves(zbox, box, moves, zone_margin)
        if not any(zm.values()):
            continue
        outline = z.outline
        for n in outline.outline.nodes:
            n.point = mv(n.point, zbox, zm)
        z.outline = outline
        zones.append(z)
        zone_rows.append({"name": z.name, "rule_area": z.type == 3,
                          "layers": [board.get_layer_name(l) if hasattr(board, "get_layer_name") else l
                                     for l in z.layers],
                          "moves": {k: v for k, v in zm.items() if v}})

    def change():
        if changed or zones:
            board.update_items(changed + zones)
    _commit(board, "Extend board", change)
    if refill and zones:
        board.refill_zones()

    new = (box[0] - moves["left"], box[1] - moves["top"], box[2] + moves["right"], box[3] + moves["bottom"])
    return {"outline_before": board_edit._box_dict(box), "outline_after": board_edit._box_dict(new),
            "edge_shapes_moved": len(changed), "zones": zone_rows}
