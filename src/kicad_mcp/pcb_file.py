"""Read a saved .kicad_pcb through pcbnew, for the PCB tools' `path` mode.

KiCad 10 still ships the SWIG `pcbnew` module, which loads a board file with no
GUI and no IPC connection. Every function here returns the same dicts as its
live counterpart in pcb_live, so a tool's answer does not depend on where it
came from -- only on whether the file was saved.

pcbnew is not thread-safe and a dense board takes seconds to load, so loads go
through one lock and the last few boards are kept, keyed by the file's mtime
and size: an edited file is read again, an unchanged one is not.
"""

from __future__ import annotations

import threading
import os
from collections import OrderedDict
from pathlib import Path

from . import pcb_common, sexpr, units
from .errors import ToolInputError

_LOCK = threading.RLock()
_CACHE: OrderedDict[tuple, object] = OrderedDict()
_CACHE_SIZE = 2


POISONED_REMEDY = "Restart the KiCad MCP server (reconnect it in /mcp, or restart the client)."


# pcbnew functions that segfault outside the PCB editor (seen on KiCad 10.0.8):
# a segfault ends the process running the call. Each
# becomes a function that raises instead, naming what to use.
_CRASHING = {
    "WriteDRCReport": ("pcbnew.WriteDRCReport crashes the process outside the PCB editor "
                       "(a NULL dereference, even on an empty BOARD()). "
                       "Use the run_drc tool instead.",
                       "Use the run_drc tool: it runs DRC through kicad-cli in its own process."),
}


_WX_APP = None


def ensure_wx_app() -> None:
    """Create this process's wx.App once, if wxPython is there.

    Without one, PLOT_CONTROLLER.OpenPlotfile blocks forever (KiCad 10.0.8, any
    thread) while holding the GIL, so no timeout fires and the server hangs."""
    global _WX_APP
    with _LOCK:
        if _WX_APP is not None:
            return
        try:
            import wx  # noqa: PLC0415 - ships with KiCad's Python
        except Exception:  # noqa: BLE001 - no wx, nothing to set up
            return
        # wx.Config defaults to the Windows registry. In embedded/headless
        # KiCad Python the inferred app name is often ``__main__``; opening
        # that registry key can fail in restricted user sessions. For an app
        # we create, install a per-user file config before PCB code uses wx.
        app = wx.GetApp()
        if app is None:
            app = wx.App(False)
            if os.name == "nt":
                root = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "kicad-mcp"
                root.mkdir(parents=True, exist_ok=True)
                config = wx.FileConfig("kicad-mcp", "kicad-mcp", str(root / "wx.ini"), "",
                                       wx.CONFIG_USE_LOCAL_FILE)
                wx.ConfigBase.Set(config)
        # An App brings message boxes of its own: these go after it.
        app.SetAssertMode(wx.APP_ASSERT_LOG)
        wx.Log.SetActiveTarget(wx.LogStderr())
        _WX_APP = app


_QUIET = False
_THREAD_LOG = threading.local()


def quiet_wx() -> None:
    """Send wx's messages and failed asserts to stderr instead of message boxes.

    pcbnew shows a modal box for a font the board uses and this PC lacks, or
    when an assert fails. With no editor window the call never returns, holding
    the GIL. Only an App can log asserts; elsewhere than on Windows making one
    needs a display or the main thread, so there asserts are silenced instead.
    """
    global _QUIET
    with _LOCK:
        try:
            import wx  # noqa: PLC0415 - ships with KiCad's Python
        except Exception:  # noqa: BLE001 - no wx, no boxes
            return
        if not _QUIET:
            wx.Log.SetActiveTarget(wx.LogStderr())
            wx.DisableAsserts()
            if os.name == "nt":
                try:
                    ensure_wx_app()
                except Exception:  # noqa: BLE001 - a restricted session can refuse it: boards must still open
                    pass
            _QUIET = True
        # wx keeps what other threads log until the main one is idle, which the server's never is.
        if not hasattr(_THREAD_LOG, "target") and not wx.IsMainThread():
            _THREAD_LOG.target = wx.LogStderr()
            wx.Log.SetThreadActiveTarget(_THREAD_LOG.target)


def guard_pcbnew(pcbnew):
    """Guard unsafe calls, keep message boxes away, and give plotting its wx.App."""
    quiet_wx()
    for name, (message, remedy) in _CRASHING.items():
        original = getattr(pcbnew, name, None)
        if original is None or getattr(original, "_kicad_mcp_guard", False):
            continue

        def refuse(*_args, _message=message, _remedy=remedy, **_kwargs):
            raise ToolInputError(_message, remedy=_remedy)

        refuse._kicad_mcp_guard = True
        refuse.__name__ = name
        setattr(pcbnew, name, refuse)
    plot = getattr(pcbnew, "PLOT_CONTROLLER", None)
    init = getattr(plot, "__init__", None) if plot is not None else None
    if init is not None and not getattr(init, "_kicad_mcp_wx", False):
        def plot_init(self, *args, **kwargs):
            ensure_wx_app()
            return init(self, *args, **kwargs)

        plot_init._kicad_mcp_wx = True
        plot.__init__ = plot_init
    return pcbnew


def pcbnew_poisoned(pcbnew) -> bool:
    """True once pcbnew's SWIG layer in this process returns raw SwigPyObject.

    That state follows board.Remove(item) when the removed item's last Python
    reference is dropped: SWIG cannot destroy it ("memory leak ... no destructor
    found") and every later proxy comes back untyped, LoadBoard included. It
    cannot be undone in-process. The probe makes a scratch board with one track
    and checks it comes back as a PCB_TRACK; it takes the track off with Delete.
    """
    try:
        board = pcbnew.BOARD()
        track = pcbnew.PCB_TRACK(board)
        board.Add(track)
        ok = type(next(iter(board.GetTracks()))).__name__ == "PCB_TRACK"
        board.Delete(track)
        return not ok
    except Exception:  # noqa: BLE001 - a failing probe is the symptom itself
        return True


def _pcbnew():
    try:
        import pcbnew  # noqa: PLC0415 - heavy, optional
    except Exception as exc:  # noqa: BLE001
        from . import handoff  # noqa: PLC0415
        why = f" KiCad's Python could not be used: {handoff.failure}" if handoff.failure else ""
        raise ToolInputError(
            f"pcbnew is not importable, so board files cannot be read: {exc}.{why}",
            remedy="Run the server with KiCad's own Python (see the README), "
                   "or open the board in KiCad and omit `path`.",
        ) from exc
    if pcbnew_poisoned(pcbnew):
        _CACHE.clear()
        raise ToolInputError(
            "pcbnew in this server process is broken (it returns raw SwigPyObject), "
            "usually after board.Remove() of an item that was then garbage-collected.",
            remedy=POISONED_REMEDY,
        )
    return guard_pcbnew(pcbnew)


def require_board_file(path: str | Path) -> Path:
    p = Path(path)
    if not p.is_file():
        raise ToolInputError(f"File not found: {p}",
                             remedy="Pass the full path of a .kicad_pcb file.")
    if p.suffix != ".kicad_pcb":
        raise ToolInputError(f"Expected a .kicad_pcb file, got {p.name}",
                             remedy="Pass a .kicad_pcb file.")
    return p.resolve()


def load(path: str | Path):
    """The pcbnew BOARD for `path`, loaded once per saved version of the file."""
    p = require_board_file(path)
    stat = p.stat()
    key = (str(p), stat.st_mtime_ns, stat.st_size)
    with _LOCK:
        if key in _CACHE:
            _CACHE.move_to_end(key)
            return _CACHE[key]
        board = _pcbnew().LoadBoard(str(p))
        if board is None:
            raise ToolInputError(f"pcbnew could not load {p.name}.",
                                 remedy="Check that the file opens in KiCad 10.")
        for stale in [k for k in _CACHE if k[0] == key[0]]:
            del _CACHE[stale]
        _CACHE[key] = board
        while len(_CACHE) > _CACHE_SIZE:
            _CACHE.popitem(last=False)
        return board


def _mm(v) -> float | None:
    return units.nm_to_mm(v)


# --- board-level reads ----------------------------------------------------


def summary(path: str) -> dict:
    pcbnew = _pcbnew()
    with _LOCK:
        board = load(path)
        drawings = list(board.GetDrawings())
        tracks = list(board.GetTracks())
        out = {
            "name": Path(path).name,
            "copper_layers": board.GetCopperLayerCount(),
            "counts": {
                "footprints": len(board.GetFootprints()),
                "tracks": sum(not isinstance(t, pcbnew.PCB_VIA) for t in tracks),
                "vias": sum(isinstance(t, pcbnew.PCB_VIA) for t in tracks),
                "zones": len(board.Zones()),
                "pads": len(board.GetPads()),
                "shapes": sum(isinstance(d, pcbnew.PCB_SHAPE) for d in drawings),
                "text": sum(isinstance(d, (pcbnew.PCB_TEXT, pcbnew.PCB_TEXTBOX))
                            for d in drawings),
                "nets": len(_net_items(board)),
            },
            "source": "file",
        }
        tb = board.GetTitleBlock()
        out["title_block"] = {
            "title": str(tb.GetTitle()), "date": str(tb.GetDate()),
            "revision": str(tb.GetRevision()), "company": str(tb.GetCompany()),
        }
        out["origin"] = units.point_to_mm(board.GetDesignSettings().GetGridOrigin())
        return out


def _net_items(board) -> list[tuple[str, int]]:
    return sorted(
        (str(name), info.GetNetCode())
        for name, info in board.GetNetsByName().items()
        if str(name)
    )


def nets(path: str) -> list[dict]:
    with _LOCK:
        return [{"name": n, "code": c} for n, c in _net_items(load(path))]


def layers(path: str) -> dict:
    with _LOCK:
        board = load(path)
        return {
            "copper_layer_count": board.GetCopperLayerCount(),
            "active_layer": None,  # a file has no active layer; that is GUI state
            "layers": [
                {
                    "name": board.GetLayerName(layer),
                    "visible": bool(board.IsLayerVisible(layer)),
                    "active": False,
                }
                for layer in board.GetEnabledLayers().Seq()
            ],
        }


def stackup(path: str) -> dict:
    """Read from the file's (setup (stackup ...)) section.

    pcbnew's GetStackupDescriptor() comes back as an unwrapped SWIG pointer in
    KiCad 10, so the stackup is parsed from the S-expression instead.
    """
    p = require_board_file(path)
    root = sexpr.parse(p.read_text(encoding="utf-8"))
    setup = sexpr.child(root, "setup")
    node = sexpr.child(setup, "stackup") if setup else None
    if node is None:
        return {"layer_count": 0, "layers": [],
                "note": "No stackup in the file; KiCad uses its default stackup."}
    out = []
    for layer in sexpr.children(node, "layer"):
        dielectric = {
            k: sexpr.value(layer, k) for k in ("epsilon_r", "loss_tangent")
            if sexpr.value(layer, k) is not None
        }
        out.append({
            "name": sexpr.as_text(layer[1]),
            "type": sexpr.value(layer, "type", ""),
            "material": sexpr.value(layer, "material", ""),
            "thickness_mm": sexpr.value(layer, "thickness"),
            "dielectric": dielectric or None,
            "enabled": True,
        })
    return {"layer_count": len(out), "layers": out}


def tracks_vias(path: str) -> list[dict]:
    pcbnew = _pcbnew()
    with _LOCK:
        items = []
        tracks = list(load(path).GetTracks())
        for t in tracks:
            if isinstance(t, pcbnew.PCB_VIA):
                continue
            items.append({
                "kind": "ArcTrack" if isinstance(t, pcbnew.PCB_ARC) else "Track",
                "net": str(t.GetNetname()),
                "start": units.point_to_mm(t.GetStart()),
                "end": units.point_to_mm(t.GetEnd()),
                "width_mm": _mm(t.GetWidth()),
            })
        for v in tracks:
            if isinstance(v, pcbnew.PCB_VIA):
                items.append({
                    "kind": "Via",
                    "net": str(v.GetNetname()),
                    "position": units.point_to_mm(v.GetPosition()),
                })
        return items


def zones(path: str) -> list[dict]:
    with _LOCK:
        return [
            {"name": str(z.GetZoneName()), "net": str(z.GetNetname()),
             "filled": bool(z.IsFilled())}
            for z in load(path).Zones()
        ]


# --- graphic shapes ------------------------------------------------------

#: Points listed per polygon; the count is always given in full.
POLY_POINT_CAP = 200


def _shape_kinds(pcbnew) -> dict:
    return {
        pcbnew.SHAPE_T_SEGMENT: "Segment",
        pcbnew.SHAPE_T_ARC: "Arc",
        pcbnew.SHAPE_T_CIRCLE: "Circle",
        pcbnew.SHAPE_T_RECTANGLE: "Rectangle",
        pcbnew.SHAPE_T_POLY: "Polygon",
        pcbnew.SHAPE_T_BEZIER: "Bezier",
    }


def shape_row(pcbnew, shape, footprint: str | None = None) -> dict:
    """One PCB_SHAPE as the dict pcb_live.shape_row builds from kipy."""
    kind = _shape_kinds(pcbnew).get(shape.GetShape(), "Unknown")
    row: dict = {
        "uuid": str(shape.m_Uuid.AsString()),
        "layer": str(shape.GetLayerName()),
        "type": kind,
        "width_mm": _mm(shape.GetWidth()),
        "filled": bool(shape.IsSolidFill()),
    }
    if footprint is not None:
        row["footprint"] = footprint
    pt = units.point_to_mm
    if kind == "Segment":
        row.update(start=pt(shape.GetStart()), end=pt(shape.GetEnd()))
    elif kind == "Arc":
        row.update(start=pt(shape.GetStart()), mid=pt(shape.GetArcMid()),
                   end=pt(shape.GetEnd()), center=pt(shape.GetCenter()),
                   radius_mm=_mm(shape.GetRadius()))
    elif kind == "Circle":
        row.update(center=pt(shape.GetCenter()), radius_mm=_mm(shape.GetRadius()))
    elif kind == "Rectangle":
        a, b = shape.GetStart(), shape.GetEnd()
        row.update(top_left={"x": _mm(min(a.x, b.x)), "y": _mm(min(a.y, b.y))},
                   bottom_right={"x": _mm(max(a.x, b.x)), "y": _mm(max(a.y, b.y))})
    elif kind == "Polygon":
        poly = shape.GetPolyShape()
        points = []
        holes = 0
        for i in range(poly.OutlineCount()):
            holes += poly.HoleCount(i)
            outline = poly.Outline(i)
            points.extend(pt(outline.CPoint(j)) for j in range(outline.PointCount()))
        row.update(outline_count=poly.OutlineCount(), hole_count=holes,
                   point_count=len(points), points=points[:POLY_POINT_CAP])
    elif kind == "Bezier":
        row.update(start=pt(shape.GetStart()), control1=pt(shape.GetBezierC1()),
                   control2=pt(shape.GetBezierC2()), end=pt(shape.GetEnd()))
    return row


def shapes(path: str, include_footprints: bool = False,
           layer: str | None = None) -> list[dict]:
    """Shapes on layers matching `layer` by the board's name for the layer
    or KiCad's standard one (a renamed User.1 answers to both).

    The layer is checked before a row is built: a dense board has tens of
    thousands of footprint graphics, and converting them all to find a
    handful on Edge.Cuts takes seconds.
    """
    pcbnew = _pcbnew()
    names: dict[int, bool] = {}

    def wanted(item) -> bool:
        if not isinstance(item, pcbnew.PCB_SHAPE):
            return False
        lid = item.GetLayer()
        if lid not in names:
            names[lid] = (pcb_common.layer_matches(item.GetLayerName(), layer)
                          or pcb_common.layer_matches(pcbnew.BOARD.GetStandardLayerName(lid), layer))
        return names[lid]

    with _LOCK:
        board = load(path)
        rows = [shape_row(pcbnew, d) for d in board.GetDrawings() if wanted(d)]
        if include_footprints:
            for fp in board.GetFootprints():
                ref = str(fp.GetReference())
                rows.extend(shape_row(pcbnew, g, ref) for g in fp.GraphicalItems()
                            if wanted(g))
        return rows


# --- board outline -------------------------------------------------------

_CUTOUT_CAP = 50
_DANGLING_CAP = 100


def _chain_summary(chain) -> dict:
    box = chain.BBox()
    return {
        "bbox": {"x": _mm(box.GetX()), "y": _mm(box.GetY()),
                 "width": _mm(box.GetWidth()), "height": _mm(box.GetHeight())},
        "area_mm2": round(abs(chain.Area()) / units.NM_PER_MM ** 2, 4),
    }


def outline(path: str) -> dict:
    """Run KiCad's own board-outline builder over Edge.Cuts and report on it.

    This is what the 3D viewer, STEP export and DRC use: board and footprint
    Edge.Cuts shapes chained into closed polygons, each with its cutouts. When
    the chain fails KiCad falls back to the bounding box, and every cutout is
    silently lost.
    """
    pcbnew = _pcbnew()
    with _LOCK:
        board = load(path)
        polys = pcbnew.SHAPE_POLY_SET()
        valid = bool(board.GetBoardPolygonOutlines(polys, False))
        edge = shapes(path, include_footprints=True, layer="Edge.Cuts")
        epsilon = _mm(board.GetOutlinesChainingEpsilon())

        outlines = []
        for i in range(polys.OutlineCount()):
            entry = _chain_summary(polys.Outline(i))
            cutouts = [_chain_summary(polys.Hole(i, j)) for j in range(polys.HoleCount(i))]
            # The polygon's own area counts cutouts as board; subtract them.
            entry["area_mm2"] = round(entry["area_mm2"] - sum(c["area_mm2"] for c in cutouts), 4)
            entry["cutout_count"] = len(cutouts)
            entry["cutouts"] = cutouts[:_CUTOUT_CAP]
            outlines.append(entry)

    dangling = pcb_common.dangling_ends(edge, epsilon)
    problems = []
    if not edge:
        problems.append("No shapes on Edge.Cuts: the board has no outline.")
    elif not valid:
        problems.append(
            "Edge.Cuts does not form closed outlines. KiCad falls back to the "
            "bounding box, so the 3D view and exports lose every cutout."
        )
    if dangling:
        problems.append(f"{len(dangling)} Edge.Cuts end(s) meet nothing within "
                        f"{epsilon} mm; see dangling_ends.")
    if len(outlines) > 1:
        problems.append(f"{len(outlines)} separate board outlines; intended only "
                        "for a panel or several boards in one file.")

    out = {
        "valid": valid,
        "outline_count": len(outlines),
        "outlines": outlines,
        "edge_cuts_shapes": {
            "board": sum("footprint" not in r for r in edge),
            "footprints": sum("footprint" in r for r in edge),
        },
        "dangling_ends": dangling[:_DANGLING_CAP],
        "problems": problems,
    }
    if not valid and not dangling and edge:
        out["hint"] = ("No open ends, so the outline likely crosses itself or "
                       "overlaps; run_drc with violation_type='invalid_outline' "
                       "gives positions.")
    return out


# --- footprints ----------------------------------------------------------


def _footprint_row(fp) -> dict:
    return {
        "reference": str(fp.GetReference()),
        "value": str(fp.GetValue()),
        "library_id": str(fp.GetFPIDAsString()),
        "position": units.point_to_mm(fp.GetPosition()),
        "rotation": round(fp.GetOrientationDegrees(), 4),
        "layer": str(fp.GetLayerName()),
    }


def footprints(path: str) -> list[dict]:
    with _LOCK:
        return [_footprint_row(fp) for fp in load(path).GetFootprints()]


_PAD_TYPES = {"PAD_ATTRIB_SMD": "SMD", "PAD_ATTRIB_PTH": "PTH",
              "PAD_ATTRIB_NPTH": "NPTH", "PAD_ATTRIB_CONN": "Connector"}
_PAD_SHAPES = {"PAD_SHAPE_CIRCLE": "circle", "PAD_SHAPE_RECTANGLE": "rectangle",
               "PAD_SHAPE_OVAL": "oval", "PAD_SHAPE_TRAPEZOID": "trapezoid",
               "PAD_SHAPE_ROUNDRECT": "roundrect",
               "PAD_SHAPE_CHAMFERED_RECT": "chamfered_rect", "PAD_SHAPE_CUSTOM": "custom"}
_DRILL_SHAPES = {"PAD_DRILL_SHAPE_CIRCLE": "circle", "PAD_DRILL_SHAPE_OBLONG": "oblong"}


def _by_value(pcbnew, names: dict) -> dict:
    return {getattr(pcbnew, k): v for k, v in names.items() if hasattr(pcbnew, k)}


def _size(v) -> dict:
    return {"x": _mm(v.x), "y": _mm(v.y)}


def pad_row(pcbnew, pad) -> dict:
    """One pad as pcb_live.pad_row builds it: type, copper shape, size, drill."""
    layer = pad.GetPrincipalLayer()
    drill = pad.GetDrillSize()
    return {
        "number": str(pad.GetNumber()),
        "net": str(pad.GetNetname()),
        "position": units.point_to_mm(pad.GetPosition()),
        "type": _by_value(pcbnew, _PAD_TYPES).get(pad.GetAttribute(), "Unknown"),
        "shape": _by_value(pcbnew, _PAD_SHAPES).get(pad.GetShape(layer), "unknown"),
        "size_mm": _size(pad.GetSize(layer)),
        "drill": None if not (drill.x or drill.y) else {
            "shape": _by_value(pcbnew, _DRILL_SHAPES).get(pad.GetDrillShape(), "unknown"),
            "size_mm": _size(drill),
        },
    }


def model_row(model) -> dict:
    """A 3D model; pcbnew keeps its offset in mm and rotation in degrees."""
    def xyz(v, digits=6):
        return {"x": round(v.x, digits), "y": round(v.y, digits), "z": round(v.z, digits)}

    return {
        "filename": str(model.m_Filename),
        "offset_mm": xyz(model.m_Offset),
        "rotation_deg": xyz(model.m_Rotation, 4),
        "scale": xyz(model.m_Scale),
        "visible": bool(model.m_Show),
    }


def footprint(path: str, reference: str, include_shapes: bool = False) -> dict | None:
    pcbnew = _pcbnew()
    with _LOCK:
        for fp in load(path).GetFootprints():
            if str(fp.GetReference()).lower() != reference.lower():
                continue
            pads = [pad_row(pcbnew, pad) for pad in fp.Pads()]
            out = {**_footprint_row(fp), "pad_count": len(pads), "pads": pads[:200],
                   "models": [model_row(m) for m in fp.Models()]}
            if include_shapes:
                grouped: dict[str, list] = {}
                for g in fp.GraphicalItems():
                    if isinstance(g, pcbnew.PCB_SHAPE):
                        row = shape_row(pcbnew, g)
                        grouped.setdefault(row["layer"], []).append(row)
                out["shapes"] = grouped
            return out
    return None
