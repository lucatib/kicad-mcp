"""Finishing touches on routed copper: teardrops at pads and vias, and length
tuning with meanders (to a target length, or to match another net / the other
half of a differential pair).

Teardrops are KiCad's own teardrop zones -- `(attr (teardrop (type padvia)))`
-- with the pad and via teardrop settings switched on, so KiCad treats them as
its own and keeps them up to date when the routing changes in the editor.
pcbnew's Python bindings cannot set a zone's teardrop type, so the zones are
written by pcbnew and marked in the file text, then the board is reloaded and
its zones filled.
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from . import pcb_file
from .board_edit import _mm, _nm, _open, _pt, _save
from .copper import _fill, _net, _netclass
from .errors import ToolInputError

MARK = "$kicad_mcp_teardrop$"
TEARDROP_PRIORITY = 30000


# --- teardrops ----------------------------------------------------------------------


def _exit_distance(pcbnew, item, layer, start, ux, uy, limit) -> float:
    """How far from `start` along (ux, uy) the copper of `item` on `layer` ends, in mm."""
    step = 0.01
    d = 0.0
    while d < limit:
        p = _pt(pcbnew, start[0] + ux * (d + step), start[1] + uy * (d + step))
        hit = item.HitTest(p, 0, layer) if isinstance(item, pcbnew.PAD) else item.HitTest(p)
        if not hit:
            return d
        d += step
    return d


def _bezier(p0, p1, p2, n=6):
    return [((1 - t) ** 2 * p0[0] + 2 * (1 - t) * t * p1[0] + t * t * p2[0],
             (1 - t) ** 2 * p0[1] + 2 * (1 - t) * t * p1[1] + t * t * p2[1]) for t in (k / n for k in range(1, n))]


def _teardrop_outline(e, u, n, r_exit, length, base_width, track_width, curved):
    tip = (e[0] + u[0] * (r_exit + length), e[1] + u[1] * (r_exit + length))
    edge = (e[0] + u[0] * r_exit, e[1] + u[1] * r_exit)
    # base corners a little inside the pad, so the curve cannot poke out of its copper
    hw, tw = base_width * 0.45, track_width / 2
    b1 = (e[0] + n[0] * hw, e[1] + n[1] * hw)
    b2 = (e[0] - n[0] * hw, e[1] - n[1] * hw)
    t1 = (tip[0] + n[0] * tw, tip[1] + n[1] * tw)
    t2 = (tip[0] - n[0] * tw, tip[1] - n[1] * tw)
    pts = [b1]
    if curved:
        c1 = (edge[0] + n[0] * tw, edge[1] + n[1] * tw)
        pts += _bezier(b1, c1, t1)
    pts += [t1, t2]
    if curved:
        c2 = (edge[0] - n[0] * tw, edge[1] - n[1] * tw)
        pts += _bezier(t2, c2, b2)
    pts.append(b2)
    return pts


def add_teardrops(board: str | Path, include: list[str] | None = None, length_ratio: float = 0.5,
                  max_length: float = 1.0, width_ratio: float = 1.0, max_width: float = 2.0,
                  curved: bool = True, max_track_ratio: float = 0.9, nets: list[str] | None = None) -> dict:
    """Teardrops where tracks meet vias and pads. Replaces the teardrops already there."""
    include = set(include or ["via", "pth"])
    bad = include - {"via", "pth", "smd"}
    if bad:
        raise ToolInputError(f"include: unknown {sorted(bad)}.", remedy='Use any of "via", "pth", "smd".')
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        removed = 0
        for z in list(pcb.Zones()):
            if z.IsTeardropArea() or str(z.GetZoneName()) == MARK:
                pcb.Remove(z)
                removed += 1
        tracks = [t for t in pcb.GetTracks() if type(t).__name__ == "PCB_TRACK"]
        vias = [v for v in pcb.GetTracks() if isinstance(v, pcbnew.PCB_VIA)] if "via" in include else []
        pads = []
        for fp in pcb.GetFootprints():
            for pad in fp.Pads():
                attr = pad.GetAttribute()
                if attr == pcbnew.PAD_ATTRIB_PTH and "pth" in include:
                    pads.append(pad)
                elif attr == pcbnew.PAD_ATTRIB_SMD and "smd" in include:
                    pads.append(pad)
        anchors = [(v, "via") for v in vias] + [(p, "pad") for p in pads]
        made, skipped = [], {"track_too_wide": 0, "too_short": 0}
        touched: dict[str, object] = {}
        for t in tracks:
            net = t.GetNetCode()
            if net <= 0 or (nets and not any(str(t.GetNetname()).strip("/") == n.strip("/") for n in nets)):
                continue
            layer = t.GetLayer()
            w = _mm(t.GetWidth())
            s, e2 = t.GetStart(), t.GetEnd()
            for here, there in ((s, e2), (e2, s)):
                for item, kind in anchors:
                    if item.GetNetCode() != net:
                        continue
                    if kind == "pad":
                        if not item.IsOnLayer(layer) or not item.HitTest(here, 0, layer):
                            continue
                        size = item.GetSize(layer) if _takes_layer(item) else item.GetSize()
                        d = _mm(min(size.x, size.y))
                    else:
                        if not item.IsOnLayer(layer) or not item.HitTest(here):
                            continue
                        d = _mm(item.GetWidth(layer)) if _takes_layer_via(item) else _mm(item.GetWidth())
                    if w >= max_track_ratio * d:
                        skipped["track_too_wide"] += 1
                        continue
                    ex, ey = _mm(here.x), _mm(here.y)
                    seg = math.hypot(_mm(there.x) - ex, _mm(there.y) - ey)
                    if seg <= 0:
                        continue
                    ux, uy = (_mm(there.x) - ex) / seg, (_mm(there.y) - ey) / seg
                    r_exit = _exit_distance(pcbnew, item, layer, (ex, ey), ux, uy, min(seg, d * 2))
                    length = min(max_length, length_ratio * d)
                    if r_exit + length > seg - 0.01:
                        length = seg - r_exit - 0.01
                    if length < 0.05:
                        skipped["too_short"] += 1
                        continue
                    base = min(max_width, width_ratio * d)
                    if base <= w:
                        continue
                    outline = _teardrop_outline((ex, ey), (ux, uy), (-uy, ux), r_exit, length, base, w, curved)
                    z = pcbnew.ZONE(pcb)
                    z.SetLayer(layer)
                    z.SetNetCode(net)
                    z.SetZoneName(MARK)
                    z.SetAssignedPriority(TEARDROP_PRIORITY)
                    z.SetPadConnection(pcbnew.ZONE_CONNECTION_FULL)
                    z.SetIslandRemovalMode(pcbnew.ISLAND_REMOVAL_MODE_NEVER)
                    z.SetMinThickness(_nm(pcbnew, 0.0254))
                    ol = z.Outline()
                    ol.NewOutline()
                    for x, y in outline:
                        ol.Append(_nm(pcbnew, x), _nm(pcbnew, y))
                    pcb.Add(z)
                    touched[item.m_Uuid.AsString()] = item
                    made.append({"net": str(t.GetNetname()), "layer": pcb.GetLayerName(layer), "at": [round(ex, 3), round(ey, 3)],
                                 "on": kind if kind == "via" else f"{item.GetParentFootprint().GetReference()}.{item.GetNumber()}"})
        for item in touched.values():
            item.SetTeardropsEnabled(True)
            item.SetTeardropBestLengthRatio(length_ratio)
            item.SetTeardropMaxLength(_nm(pcbnew, max_length))
            item.SetTeardropBestWidthRatio(width_ratio)
            item.SetTeardropMaxWidth(_nm(pcbnew, max_width))
            item.SetTeardropCurved(curved)
            item.SetTeardropMaxTrackWidth(max_track_ratio)
        _save(pcbnew, pcb, path)
    _mark_teardrops(path)
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(path)
        kept = sum(1 for z in pcb.Zones() if z.IsTeardropArea())
        _fill(pcbnew, pcb)
        _save(pcbnew, pcb, path)
    return {"board": str(path), "teardrops": len(made), "replaced": removed, "recognised_by_kicad": kept,
            "skipped": skipped, "where": made[:100]}


def _takes_layer(pad) -> bool:
    try:
        pad.GetSize(0)
        return True
    except TypeError:
        return False


def _takes_layer_via(via) -> bool:
    try:
        via.GetWidth(0)
        return True
    except TypeError:
        return False


def _mark_teardrops(path: Path) -> None:
    """Give our zones KiCad's teardrop attribute (and drop the marker name)."""
    text = path.read_text(encoding="utf-8")
    pattern = re.compile(r'(\(name\s+"' + re.escape(MARK) + r'"\))')
    text = pattern.sub('(attr (teardrop (type padvia)))', text)
    path.write_text(text, encoding="utf-8")


def remove_teardrops(board: str | Path) -> dict:
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        gone = 0
        for z in list(pcb.Zones()):
            if z.IsTeardropArea() or str(z.GetZoneName()) == MARK:
                pcb.Remove(z)
                gone += 1
        for fp in pcb.GetFootprints():
            for pad in fp.Pads():
                pad.SetTeardropsEnabled(False)
        for v in pcb.GetTracks():
            if isinstance(v, pcbnew.PCB_VIA):
                v.SetTeardropsEnabled(False)
        _fill(pcbnew, pcb)
        _save(pcbnew, pcb, path)
    return {"board": str(path), "removed": gone}


# --- length tuning ----------------------------------------------------------------------


def net_length(pcbnew, pcb, netcode: int) -> float:
    return sum(_mm(t.GetLength()) for t in pcb.GetTracks()
               if t.GetNetCode() == netcode and not isinstance(t, pcbnew.PCB_VIA))


def _bump(a: float, A: float, g: float) -> list[tuple[float, float]]:
    """One single-sided meander bump from x=a, height A, legs g apart, 45-degree corners."""
    c = min(A / 3, g / 2)
    bw = g + 2 * c
    return [(a, 0), (a + c, c), (a + c, A - c), (a + 2 * c, A), (a + bw - 2 * c, A),
            (a + bw - c, A - c), (a + bw - c, c), (a + bw, 0)]


def _path_len(pts) -> float:
    return sum(math.hypot(b[0] - a[0], b[1] - a[1]) for a, b in zip(pts, pts[1:]))


def _meander(seg_len: float, count: int, A: float, g: float, margin: float):
    """Local (x along, y across) polyline from 0 to seg_len with `count` bumps; None if they do not fit."""
    c = min(A / 3, g / 2)
    bw = g + 2 * c
    period = 2 * bw
    usable = seg_len - 2 * margin
    if count < 1 or count * period - bw > usable + 1e-9:
        return None
    start = margin + (usable - (count * period - bw)) / 2
    pts = [(0.0, 0.0)]
    for k in range(count):
        pts += _bump(start + k * period, A, g)
    pts.append((seg_len, 0.0))
    clean = [pts[0]]
    for p in pts[1:]:
        if math.hypot(p[0] - clean[-1][0], p[1] - clean[-1][1]) > 1e-6:
            clean.append(p)
    return clean


def _extra(seg_len, count, A, g, margin) -> float:
    pts = _meander(seg_len, count, A, g, margin)
    return -1.0 if pts is None else _path_len(pts) - seg_len


def _solve_amplitude(seg_len, count, want, g, margin, a_min, a_max) -> float | None:
    if _extra(seg_len, count, a_max, g, margin) < want - 1e-6:
        return None
    lo, hi = a_min, a_max
    if _extra(seg_len, count, lo, g, margin) > want:
        return lo
    for _ in range(60):
        mid = (lo + hi) / 2
        if _extra(seg_len, count, mid, g, margin) < want:
            lo = mid
        else:
            hi = mid
    return hi


def _obstacles(pcbnew, pcb, layer, netcode, box):
    """Copper shapes of other nets on `layer` near `box` (mm), with their own extra clearance 0."""
    x0, y0, x1, y1 = box
    out = []

    def near(bb):
        return not (_mm(bb.GetRight()) < x0 or _mm(bb.GetLeft()) > x1 or _mm(bb.GetBottom()) < y0 or _mm(bb.GetTop()) > y1)
    for t in pcb.GetTracks():
        if t.GetNetCode() == netcode or not t.IsOnLayer(layer):
            continue
        if near(t.GetBoundingBox()):
            out.append(t.GetEffectiveShape(layer))
    for fp in pcb.GetFootprints():
        for pad in fp.Pads():
            if pad.GetNetCode() == netcode or not pad.IsOnLayer(layer):
                continue
            if near(pad.GetBoundingBox()):
                out.append(pad.GetEffectiveShape(layer))
    edges = [d for d in pcb.GetDrawings() if d.GetLayer() == pcbnew.Edge_Cuts and near(d.GetBoundingBox())]
    return out, edges


def tune_length(board: str | Path, net: str, target_length: float | None = None, match: str | None = None,
                tolerance: float = 0.05, max_amplitude: float = 2.0, gap: float | None = None,
                layer: str | None = None) -> dict:
    """Add meanders to `net` until it is `target_length` mm long, or as long as `match`."""
    if (target_length is None) == (match is None):
        raise ToolInputError("Give target_length (mm) or match (a net to match), not both.")
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(board)
        n = _net(pcb, net)
        code = n.GetNetCode()
        before = net_length(pcbnew, pcb, code)
        if match is not None:
            other = _net(pcb, match)
            target = net_length(pcbnew, pcb, other.GetNetCode())
        else:
            target = float(target_length)
        want = target - before
        result = {"board": str(path), "net": str(n.GetNetname()), "length_before_mm": round(before, 3),
                  "target_mm": round(target, 3)}
        if before == 0:
            raise ToolInputError(f"{n.GetNetname()} has no tracks to tune.", remedy="Route it first.")
        if want <= tolerance:
            result.update({"length_after_mm": round(before, 3), "added_mm": 0.0,
                           "note": "Already within tolerance." if want >= -tolerance
                           else "The net is longer than the target; meanders cannot shorten it."})
            return result
        cls = _netclass(pcb, n)
        clearance = _mm(cls.GetClearance())
        edge_clear = _mm(pcb.GetDesignSettings().m_CopperEdgeClearance)
        segs = [t for t in pcb.GetTracks() if type(t).__name__ == "PCB_TRACK" and t.GetNetCode() == code
                and (layer is None or pcb.GetLayerName(t.GetLayer()) == layer)]
        segs.sort(key=lambda t: -t.GetLength())
        replaced, laid, done_extra = [], [], 0.0
        for t in segs:
            need = want - done_extra
            if need <= tolerance:
                break
            w = _mm(t.GetWidth())
            g = (gap if gap is not None else max(clearance, w)) + w
            margin = max(2 * w, g)
            sx, sy, ex, ey = _mm(t.GetStart().x), _mm(t.GetStart().y), _mm(t.GetEnd().x), _mm(t.GetEnd().y)
            L = math.hypot(ex - sx, ey - sy)
            if L < 2 * margin + g:
                continue
            ux, uy = (ex - sx) / L, (ey - sy) / L
            lay = t.GetLayer()
            box = (min(sx, ex) - max_amplitude - 1, min(sy, ey) - max_amplitude - 1,
                   max(sx, ex) + max_amplitude + 1, max(sy, ey) + max_amplitude + 1)
            obstacles, edges = _obstacles(pcbnew, pcb, lay, code, box)
            best = None
            max_count = int((L - 2 * margin + g) // (2 * (g + 2 * min(max_amplitude / 3, g / 2)))) or 1
            for side in (1, -1):
                for count in range(1, max_count + 1):
                    for scale in (1.0, 0.75, 0.5, 0.35, 0.25):
                        a_max = max_amplitude * scale
                        amp = _solve_amplitude(L, count, need, g, margin, max(w, 0.1), a_max)
                        partial = amp is None
                        if partial:
                            amp = a_max
                        pts = _meander(L, count, amp, g, margin)
                        if pts is None:
                            continue
                        world = [(sx + ux * x - uy * y * side, sy + uy * x + ux * y * side) for x, y in pts]
                        if _collides(pcbnew, world, w, lay, obstacles, edges, clearance, edge_clear):
                            continue
                        gain = _path_len(pts) - L
                        if best is None or (not partial and best[3]) or (partial == best[3] and gain > best[2]):
                            best = (world, count, gain, partial, amp)
                        break
                    if best is not None and not best[3]:
                        break
                if best is not None and not best[3]:
                    break
            if best is None:
                continue
            world, count, gain, partial, amp = best
            replaced.append(t)
            laid.append((t, world, w, lay))
            done_extra += gain
            result.setdefault("meanders", []).append({"segment_from": [round(sx, 3), round(sy, 3)],
                                                      "segment_to": [round(ex, 3), round(ey, 3)],
                                                      "bumps": count, "amplitude_mm": round(amp, 3),
                                                      "added_mm": round(gain, 3)})
        new_tracks = []
        for t, world, w, lay in laid:
            netname = str(t.GetNetname())
            for (x1, y1), (x2, y2) in zip(world, world[1:]):
                new_tracks.append((netname, pcb.GetLayerName(lay), round(x1, 5), round(y1, 5), round(x2, 5),
                                   round(y2, 5), w))
        removed_ids = [t.m_Uuid.AsString() for t in replaced]
        result.update({"length_after_mm": round(before + done_extra, 3), "added_mm": round(done_extra, 3),
                       "short_by_mm": round(max(0.0, want - done_extra), 3)})
        if want - done_extra > tolerance:
            result["note"] = ("Not enough free room for all of it: raise max_amplitude, free space beside the "
                              "longest straight runs, or tune on another layer.")
        return {"result": result, "removed_ids": removed_ids, "tracks": new_tracks, "path": path}


def _collides(pcbnew, world, width, layer, obstacles, edges, clearance, edge_clear) -> bool:
    w = _nm(pcbnew, width)
    for (x1, y1), (x2, y2) in zip(world, world[1:]):
        seg = pcbnew.SHAPE_SEGMENT(_pt(pcbnew, x1, y1), _pt(pcbnew, x2, y2), w)
        for shape in obstacles:
            if seg.Collide(shape, _nm(pcbnew, clearance)):
                return True
        for e in edges:
            if seg.Collide(e.GetEffectiveShape(), _nm(pcbnew, edge_clear)):
                return True
    return False


def apply_tuning(plan: dict) -> dict:
    """Write a tune_length plan into the file: the straight segments out, the meanders in."""
    path = plan["path"]
    gone = set(plan["removed_ids"])
    with pcb_file._LOCK:
        pcbnew, pcb, path = _open(path)
        for t in list(pcb.GetTracks()):
            if t.m_Uuid.AsString() in gone:
                pcb.Remove(t)
        for net, layer, x1, y1, x2, y2, w in plan["tracks"]:
            t = pcbnew.PCB_TRACK(pcb)
            t.SetStart(_pt(pcbnew, x1, y1))
            t.SetEnd(_pt(pcbnew, x2, y2))
            t.SetWidth(_nm(pcbnew, w))
            t.SetLayer(pcb.GetLayerID(layer))
            t.SetNet(pcb.FindNet(net))
            pcb.Add(t)
        _save(pcbnew, pcb, path)
    return plan["result"]
