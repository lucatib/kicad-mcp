"""Drawing on a board: tracks, vias, copper zones, rule areas, thermal vias, text and graphics.

Everything here edits a .kicad_pcb through pcbnew; the server lays tracks and
vias on the board open in KiCad live instead (pcb_live), and alerts the user to
reload a board file written under an open editor.

Sizes left out come from the net's class (track width, via size), so a track
drawn here is what KiCad's router would draw. Shapes are lists of [x, y] in mm.
"""

from __future__ import annotations

import fnmatch
import math
from pathlib import Path

from . import board_edit, pcb_file
from .board_edit import _mm, _nm, _open, _pt, _save
from .errors import ToolInputError

CONNECTIONS = {"thermal": "ZONE_CONNECTION_THERMAL", "solid": "ZONE_CONNECTION_FULL",
               "none": "ZONE_CONNECTION_NONE", "tht_thermal": "ZONE_CONNECTION_THT_THERMAL"}


def _layer_id(pcbnew, pcb, name: str) -> int:
    lid = pcb.GetLayerID(name)
    if lid < 0:
        aliases = {"F.SilkS": "F.Silkscreen", "B.SilkS": "B.Silkscreen", "F.Silkscreen": "F.SilkS",
                   "B.Silkscreen": "B.SilkS", "Cmts.User": "User.Comments", "User.Comments": "Cmts.User",
                   "Dwgs.User": "User.Drawings", "User.Drawings": "Dwgs.User"}
        if name in aliases:
            lid = pcb.GetLayerID(aliases[name])
    if lid < 0 or not pcb.IsLayerEnabled(lid):
        enabled = [pcb.GetLayerName(i) for i in pcb.GetEnabledLayers().Seq()]
        raise ToolInputError(f"The board has no layer {name!r}.",
                             remedy="Layers it has: " + ", ".join(enabled))
    return lid


def _net(pcb, name: str | None):
    if not name:
        return None
    net = pcb.FindNet(name)
    if net is None:
        alt = pcb.FindNet("/" + name) if not name.startswith("/") else None
        if alt is not None:
            return alt
        names = sorted(str(n) for n in pcb.GetNetsByName().keys() if str(n))
        close = [n for n in names if name.lower().strip("/") in n.lower()][:10]
        raise ToolInputError(f"The board has no net {name!r}.",
                             remedy="Close matches: " + ", ".join(close) if close else "Call list_nets.")
    return net


def _netclass(pcb, net):
    """The net's effective class through NET_SETTINGS: NETINFO_ITEM.GetNetClass()
    comes back as a bare SwigPyObject in KiCad 10's bindings."""
    settings = pcb.GetDesignSettings().m_NetSettings
    try:
        return settings.GetEffectiveNetClass(net.GetNetname())
    except Exception:  # noqa: BLE001
        return settings.GetDefaultNetclass()


def _polygon(points, rect, pcb, inset: float = 0.0) -> list[tuple[float, float]]:
    """A closed outline in mm from `points`, `rect` {x, y, width, height}, or the board outline ("board")."""
    if points == "board" or rect == "board":
        box = pcb.GetBoardEdgesBoundingBox()
        if box.GetWidth() <= 0:
            raise ToolInputError("The board has no outline to follow.",
                                 remedy="Draw one with set_board_outline, or pass points.")
        x0, y0, x1, y1 = _mm(box.GetX()), _mm(box.GetY()), _mm(box.GetRight()), _mm(box.GetBottom())
        return [(x0 + inset, y0 + inset), (x1 - inset, y0 + inset), (x1 - inset, y1 - inset), (x0 + inset, y1 - inset)]
    if rect:
        try:
            x, y, w, h = (float(rect[k]) for k in ("x", "y", "width", "height"))
        except (KeyError, TypeError, ValueError) as exc:
            raise ToolInputError("rect needs x, y, width and height in mm.") from exc
        return [(x, y), (x + w, y), (x + w, y + h), (x, y + h)]
    if not points or len(points) < 3:
        raise ToolInputError("An area needs at least 3 points, a rect, or 'board'.",
                             remedy='e.g. points=[[0,0],[30,0],[30,20],[0,20]], or rect={"x":0,"y":0,"width":30,"height":20}.')
    return [(float(p[0]), float(p[1])) for p in points]


# --- tracks and vias ---------------------------------------------------------


def plan_tracks(pcb, tracks: list[dict]) -> list[tuple]:
    """(net, layer, x1, y1, x2, y2, width) per segment, width from the net class when left out."""
    out = []
    for i, spec in enumerate(tracks):
        pts = spec.get("points")
        if not pts or len(pts) < 2:
            raise ToolInputError(f"Track {i + 1} needs at least two points.",
                                 remedy='Each track is {"net", "layer", "points": [[x,y], [x,y], ...], "width"}.')
        net = _net(pcb, spec.get("net"))
        width = spec.get("width")
        if width is None:
            width = _mm(_netclass(pcb, net).GetTrackWidth()) if net is not None else 0.25
        layer = spec.get("layer", "F.Cu")
        for a, b in zip(pts, pts[1:]):
            out.append((net.GetNetname() if net is not None else "", layer,
                        float(a[0]), float(a[1]), float(b[0]), float(b[1]), float(width)))
    return out


def plan_vias(pcb, vias: list[dict]) -> list[tuple]:
    """(net, x, y, diameter, drill) per via, sizes from the net class when left out."""
    out = []
    for i, spec in enumerate(vias):
        if "x" not in spec or "y" not in spec:
            raise ToolInputError(f"Via {i + 1} needs x and y.")
        net = _net(pcb, spec.get("net"))
        nc = _netclass(pcb, net) if net is not None else None
        dia = spec.get("diameter") or (_mm(nc.GetViaDiameter()) if nc else 0.6)
        drill = spec.get("drill") or (_mm(nc.GetViaDrill()) if nc else 0.3)
        if drill >= dia:
            raise ToolInputError(f"Via {i + 1}: drill {drill} mm is not smaller than its {dia} mm diameter.")
        out.append((net.GetNetname() if net is not None else "", float(spec["x"]), float(spec["y"]),
                    float(dia), float(drill)))
    return out


def add_tracks_vias(board: str | Path, tracks: list[dict] | None = None,
                    vias: list[dict] | None = None) -> dict:
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        segs = plan_tracks(pcb, tracks or [])
        holes = plan_vias(pcb, vias or [])
        for net, layer, x1, y1, x2, y2, width in segs:
            t = pcbnew.PCB_TRACK(pcb)
            t.SetStart(_pt(pcbnew, x1, y1))
            t.SetEnd(_pt(pcbnew, x2, y2))
            t.SetWidth(_nm(pcbnew, width))
            t.SetLayer(_layer_id(pcbnew, pcb, layer))
            if net:
                t.SetNet(pcb.FindNet(net))
            pcb.Add(t)
        for net, x, y, dia, drill in holes:
            v = pcbnew.PCB_VIA(pcb)
            v.SetPosition(_pt(pcbnew, x, y))
            v.SetWidth(_nm(pcbnew, dia))
            v.SetDrill(_nm(pcbnew, drill))
            v.SetViaType(pcbnew.VIATYPE_THROUGH)
            if net:
                v.SetNet(pcb.FindNet(net))
            pcb.Add(v)
        _save(pcbnew, pcb, path)
    return {"board": str(path), "tracks_added": len(segs), "vias_added": len(holes),
            "segments": [{"net": s[0], "layer": s[1], "from": [s[2], s[3]], "to": [s[4], s[5]], "width": s[6]}
                         for s in segs][:50]}


def thermal_via_grid(pcb, reference: str, pad: str | None, rows: int, cols: int, pitch: float | None,
                     diameter: float, drill: float, net: str | None) -> list[dict]:
    """Via positions filling a pad (default: the footprint's largest pad, its exposed pad)."""
    fp = board_edit._find(pcb, reference)
    pads = list(fp.Pads())
    if pad is not None:
        chosen = [p for p in pads if str(p.GetNumber()) == str(pad)]
        if not chosen:
            raise ToolInputError(f"{reference} has no pad {pad!r}.",
                                 remedy="get_footprint lists its pads.")
        target = max(chosen, key=lambda p: p.GetSize().x * p.GetSize().y)
    else:
        target = max(pads, key=lambda p: p.GetSize().x * p.GetSize().y)
    box = target.GetBoundingBox()
    w, h = _mm(box.GetWidth()), _mm(box.GetHeight())
    cx, cy = _mm(target.GetPosition().x), _mm(target.GetPosition().y)
    if pitch is None:
        pitch = max(diameter * 2.0, 1.0)
    if rows <= 0 or cols <= 0:
        cols = max(1, int((w - diameter) // pitch) + 1)
        rows = max(1, int((h - diameter) // pitch) + 1)
    net_name = net or str(target.GetNetname())
    out = []
    for r in range(rows):
        for c in range(cols):
            out.append({"net": net_name, "x": round(cx + (c - (cols - 1) / 2) * pitch, 4),
                        "y": round(cy + (r - (rows - 1) / 2) * pitch, 4),
                        "diameter": diameter, "drill": drill})
    return out


# --- zones and rule areas ------------------------------------------------------


def add_zone(board: str | Path, net: str | None, layers: list[str], points=None, rect=None,
             inset: float = 0.0, name: str = "", clearance: float | None = None,
             min_thickness: float | None = None, connection: str = "thermal",
             thermal_gap: float | None = None, thermal_spoke: float | None = None,
             priority: int = 0, remove_islands: str = "always", min_island_area: float | None = None,
             hatched: bool = False, fill: bool = True) -> dict:
    if connection not in CONNECTIONS:
        raise ToolInputError(f"Unknown pad connection {connection!r}.",
                             remedy="Use thermal, solid, none or tht_thermal.")
    islands = {"always": "ISLAND_REMOVAL_MODE_ALWAYS", "never": "ISLAND_REMOVAL_MODE_NEVER",
               "area": "ISLAND_REMOVAL_MODE_AREA"}
    if remove_islands not in islands:
        raise ToolInputError("remove_islands is always, never or area.")
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        outline = _polygon(points, rect, pcb, inset)
        zone = pcbnew.ZONE(pcb)
        lset = pcbnew.LSET()
        for layer in layers or ["F.Cu"]:
            lid = _layer_id(pcbnew, pcb, layer)
            if not pcbnew.IsCopperLayer(lid):
                raise ToolInputError(f"{layer} is not a copper layer: a copper zone needs one.",
                                     remedy="For a keepout use add_rule_area.")
            lset.AddLayer(lid)
        zone.SetLayerSet(lset)
        n = _net(pcb, net)
        if n is not None:
            zone.SetNet(n)
        poly = zone.Outline()
        poly.NewOutline()
        for x, y in outline:
            poly.Append(_nm(pcbnew, x), _nm(pcbnew, y))
        if name:
            zone.SetZoneName(name)
        if clearance is not None:
            zone.SetLocalClearance(_nm(pcbnew, clearance))
        if min_thickness is not None:
            zone.SetMinThickness(_nm(pcbnew, min_thickness))
        zone.SetPadConnection(getattr(pcbnew, CONNECTIONS[connection]))
        if thermal_gap is not None:
            zone.SetThermalReliefGap(_nm(pcbnew, thermal_gap))
        if thermal_spoke is not None:
            zone.SetThermalReliefSpokeWidth(_nm(pcbnew, thermal_spoke))
        zone.SetAssignedPriority(int(priority))
        zone.SetIslandRemovalMode(getattr(pcbnew, islands[remove_islands]))
        if min_island_area is not None:
            zone.SetMinIslandArea(int(min_island_area * 1e12))
        if hatched:
            zone.SetFillMode(pcbnew.ZONE_FILL_MODE_HATCH_PATTERN)
        pcb.Add(zone)
        filled = _fill(pcbnew, pcb) if fill else None
        _save(pcbnew, pcb, path)
        area = _zone_area(pcbnew, zone)
    return {"board": str(path), "zone": name or None, "net": net, "layers": layers,
            "outline": [list(p) for p in outline], "filled": filled, "filled_area_mm2": area}


def _zone_area(pcbnew, zone) -> float | None:
    try:
        zone.CalculateFilledArea()
        return round(zone.GetFilledArea() / 1e12, 3)
    except Exception:  # noqa: BLE001
        return None


def add_rule_area(board: str | Path, layers: list[str], points=None, rect=None, inset: float = 0.0,
                  name: str = "", no_tracks: bool = True, no_vias: bool = True, no_pads: bool = False,
                  no_copper_pour: bool = True, no_footprints: bool = False) -> dict:
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        outline = _polygon(points, rect, pcb, inset)
        zone = pcbnew.ZONE(pcb)
        zone.SetIsRuleArea(True)
        lset = pcbnew.LSET()
        for layer in layers or ["F.Cu", "B.Cu"]:
            lset.AddLayer(_layer_id(pcbnew, pcb, layer))
        zone.SetLayerSet(lset)
        poly = zone.Outline()
        poly.NewOutline()
        for x, y in outline:
            poly.Append(_nm(pcbnew, x), _nm(pcbnew, y))
        if name:
            zone.SetZoneName(name)
        zone.SetDoNotAllowTracks(no_tracks)
        zone.SetDoNotAllowVias(no_vias)
        zone.SetDoNotAllowPads(no_pads)
        zone.SetDoNotAllowZoneFills(no_copper_pour)
        zone.SetDoNotAllowFootprints(no_footprints)
        pcb.Add(zone)
        _fill(pcbnew, pcb)
        _save(pcbnew, pcb, path)
    return {"board": str(path), "rule_area": name or None, "layers": layers,
            "outline": [list(p) for p in outline],
            "keeps_out": [k for k, v in (("tracks", no_tracks), ("vias", no_vias), ("pads", no_pads),
                                         ("copper_pour", no_copper_pour), ("footprints", no_footprints)) if v]}


def _fill(pcbnew, pcb) -> int:
    zones = [z for z in pcb.Zones() if not z.GetIsRuleArea()]
    if zones:
        pcbnew.ZONE_FILLER(pcb).Fill(zones)
    return len(zones)


def fill_zones(board: str | Path) -> dict:
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        count = _fill(pcbnew, pcb)
        _save(pcbnew, pcb, path)
        rows = [{"name": str(z.GetZoneName()), "net": str(z.GetNetname()),
                 "layers": [pcb.GetLayerName(i) for i in z.GetLayerSet().Seq()],
                 "filled_area_mm2": _zone_area(pcbnew, z)}
                for z in pcb.Zones() if not z.GetIsRuleArea()]
    return {"board": str(path), "zones_filled": count, "zones": rows}


def remove_zones(board: str | Path, name: str | None = None, net: str | None = None,
                 rule_areas: bool = False) -> dict:
    if not name and not net:
        raise ToolInputError("Say which zones: name and/or net (globs).")
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        gone = []
        for z in list(pcb.Zones()):
            if z.GetIsRuleArea() != rule_areas:
                continue
            if name and not fnmatch.fnmatch(str(z.GetZoneName()), name):
                continue
            if net and not fnmatch.fnmatch(str(z.GetNetname()), net):
                continue
            gone.append({"name": str(z.GetZoneName()), "net": str(z.GetNetname())})
            pcb.Delete(z)
        _save(pcbnew, pcb, path)
    return {"board": str(path), "removed": gone}


# --- text and graphics ----------------------------------------------------------


def add_text(board: str | Path, text: str, x: float, y: float, layer: str = "F.SilkS",
             size: float = 1.0, thickness: float | None = None, angle: float = 0.0,
             bold: bool = False, italic: bool = False, justify: str = "center",
             knockout: bool = False) -> dict:
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        lid = _layer_id(pcbnew, pcb, layer)
        t = pcbnew.PCB_TEXT(pcb)
        t.SetText(text)
        t.SetLayer(lid)
        t.SetPosition(_pt(pcbnew, x, y))
        t.SetTextSize(pcbnew.VECTOR2I(_nm(pcbnew, size), _nm(pcbnew, size)))
        t.SetTextThickness(_nm(pcbnew, thickness if thickness else size * (0.2 if bold else 0.15)))
        t.SetTextAngleDegrees(float(angle))
        t.SetBold(bold)
        t.SetItalic(italic)
        t.SetHorizJustify({"left": pcbnew.GR_TEXT_H_ALIGN_LEFT, "right": pcbnew.GR_TEXT_H_ALIGN_RIGHT}
                          .get(justify, pcbnew.GR_TEXT_H_ALIGN_CENTER))
        if pcbnew.IsBackLayer(lid):
            t.SetMirrored(True)
        if knockout:
            t.SetIsKnockout(True)
        pcb.Add(t)
        _save(pcbnew, pcb, path)
    return {"board": str(path), "text": text, "layer": layer, "x": x, "y": y,
            "mirrored": layer.startswith("B.")}


SHAPES = ("line", "rect", "circle", "arc", "polygon")


def add_graphics(board: str | Path, shapes: list[dict]) -> dict:
    """Lines, rectangles, circles, arcs and polygons on any layer."""
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        made = []
        for i, spec in enumerate(shapes):
            kind = spec.get("type")
            if kind not in SHAPES:
                raise ToolInputError(f"Shape {i + 1}: type {kind!r}.", remedy="Use " + ", ".join(SHAPES) + ".")
            lid = _layer_id(pcbnew, pcb, spec.get("layer", "F.SilkS"))
            s = pcbnew.PCB_SHAPE(pcb)
            s.SetLayer(lid)
            s.SetWidth(_nm(pcbnew, spec.get("width", 0.15)))
            if kind == "line":
                s.SetShape(pcbnew.SHAPE_T_SEGMENT)
                s.SetStart(_pt(pcbnew, *spec["start"]))
                s.SetEnd(_pt(pcbnew, *spec["end"]))
            elif kind == "rect":
                s.SetShape(pcbnew.SHAPE_T_RECTANGLE)
                s.SetStart(_pt(pcbnew, spec["x"], spec["y"]))
                s.SetEnd(_pt(pcbnew, spec["x"] + spec["width_mm"], spec["y"] + spec["height_mm"])
                         if "width_mm" in spec else _pt(pcbnew, *spec["end"]))
            elif kind == "circle":
                s.SetShape(pcbnew.SHAPE_T_CIRCLE)
                s.SetCenter(_pt(pcbnew, *spec["center"]))
                s.SetEnd(_pt(pcbnew, spec["center"][0] + spec["radius"], spec["center"][1]))
            elif kind == "arc":
                s.SetShape(pcbnew.SHAPE_T_ARC)
                cx, cy = spec["center"]
                r = spec["radius"]
                a0, a1 = math.radians(spec["start_angle"]), math.radians(spec["end_angle"])
                mid = (a0 + a1) / 2
                s.SetArcGeometry(_pt(pcbnew, cx + r * math.cos(a0), cy + r * math.sin(a0)),
                                 _pt(pcbnew, cx + r * math.cos(mid), cy + r * math.sin(mid)),
                                 _pt(pcbnew, cx + r * math.cos(a1), cy + r * math.sin(a1)))
            else:
                s.SetShape(pcbnew.SHAPE_T_POLY)
                pts = spec["points"]
                chain = pcbnew.SHAPE_LINE_CHAIN()
                for x, y in pts:
                    chain.Append(_nm(pcbnew, x), _nm(pcbnew, y))
                chain.SetClosed(True)
                s.SetPolyShape(pcbnew.SHAPE_POLY_SET(chain))
                s.SetFilled(bool(spec.get("filled", False)))
            if kind in ("rect", "circle") and spec.get("filled"):
                s.SetFilled(True)
            pcb.Add(s)
            made.append({"type": kind, "layer": pcb.GetLayerName(lid)})
        _save(pcbnew, pcb, path)
    return {"board": str(path), "added": made}
