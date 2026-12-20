"""Saved-board geometric analysis and guarded copper proposals."""
from collections import Counter
import math
import tempfile
from pathlib import Path

import numpy as np
import shapely as g

from . import board_edit, cli, copper, layout_review as lr, optimizer, pcb_file
from .errors import ToolInputError
from .layout_review import xy


def positive(*values):
    if not all(math.isfinite(x) and x > 0 for x in values):
        raise ToolInputError("Expected finite positive dimensions.")


def examine(install, path):
    """DRC on a board, its findings read before the next run overwrites the report."""
    drc = cli.pcb_drc(install, path, refill_zones=True)
    if not drc.get("report_file"):
        raise ToolInputError("DRC gave no report, so the edit cannot be checked.")
    return drc | {"findings": optimizer.drc_findings(drc)}


def introduced(before, after):
    """What an edit brings that the board did not have: faults that refuse it, and harmless warnings.

    Errors are matched one by one and open connections net by net, so an old
    one going away never pays for a new one. Warnings about copper (a dangling
    track) are faults too; those about silkscreen, courtyards or libraries are not.
    """
    (old_errors, old_opens), (errors, opens) = before["findings"], after["findings"]
    faults = Counter(kind for (kind, _), n in (errors - old_errors).items() for _ in range(n))
    warnings = {}
    for kind, n in (Counter(after["counts_by_type"]) - Counter(before["counts_by_type"])).items():
        if kind in faults:
            continue
        if optimizer.NOT_COPPER.search(kind):
            warnings[kind] = n
        else:
            faults[kind] = n
    rows = [f"{n} {kind}" for kind, n in sorted(faults.items())]
    return rows + [f"an open connection on {net}" for net in sorted(opens - old_opens)], warnings


def edit(install, board, apply, operation):
    """Try `operation` on a copy and publish it only if DRC finds nothing new."""
    src = pcb_file.require_board_file(board).resolve()
    initial = src.read_bytes()
    with tempfile.TemporaryDirectory() as tmp:
        path = optimizer.stage(src, Path(tmp))
        before = examine(install, path)
        with pcb_file._LOCK:
            result = operation(path)
        after = examine(install, path)
        faults, warnings = introduced(before, after)
        result.update(applied=False, errors=after["counts_by_severity"].get("error", 0),
                      errors_before=before["counts_by_severity"].get("error", 0),
                      unconnected=after["unconnected_count"], violations=after["violations"][:10])
        if warnings:
            result["new_warnings"] = warnings
        if faults:
            result["reason"] = "Not applicable, it would add: " + ", ".join(faults)
        if "publishable" in result:
            result["publishable"] = bool(result["publishable"] and not faults)
        if apply and not faults and result.get("publishable", True):
            result.update(optimizer.publish(src, initial, path.read_bytes()))
        return result


def plane(api, pcb, net, layer):
    return g.union_all([lr.polygon(api, z.GetFilledPolysList(layer)) for z in pcb.Zones()
                        if z.GetNetname() == net and z.HasFilledPolysForLayer(layer)])


def dimensions(pcb, net):
    settings = pcb.GetDesignSettings()
    rule = board_edit._rule(settings.m_NetSettings.GetEffectiveNetClass(net))
    drill = max(rule.via_drill, settings.m_MinThroughDrill / 1e6)
    diameter = max(rule.via_diameter, settings.m_ViasMinSize / 1e6,
                   drill + 2 * settings.m_ViasMinAnnularWidth / 1e6)
    return diameter, drill, max(rule.width, settings.m_TrackMinWidth / 1e6)


def holes(path, net, pitch, diameter=None, drill=None, fence=None, offset=0):
    api, pcb = pcb_file._pcbnew(), pcb_file.load(path)
    size, bore, _ = dimensions(pcb, net)
    diameter = size if diameter is None else diameter
    drill = bore if drill is None else drill
    positive(pitch, diameter, drill)
    if pitch <= diameter or drill >= diameter:
        raise ToolInputError("Require pitch > diameter > drill.")
    region = plane(api, pcb, net, api.F_Cu).intersection(plane(api, pcb, net, api.B_Cu))
    if region.is_empty:
        raise ToolInputError("Refill overlapping front and back ground zones first.")
    region = region.buffer(-diameter/2)
    if region.is_empty:
        raise ToolInputError("Not enough shared plane area.")
    for t in pcb.GetTracks():
        if isinstance(t, api.PCB_VIA):
            width = max(t.GetWidth(api.F_Cu), t.GetWidth(api.B_Cu))/1e6
            region = region.difference(g.Point(xy(t.GetPosition())).buffer((diameter+width)/2+.2))
    if fence is None:
        x, y, r, b = region.bounds
        if region.is_empty or (1+(r-x)/pitch)*(1+(b-y)/pitch) > 50000:
            raise ToolInputError("Check area or increase pitch.")
        points = (g.Point(i, j) for i in np.arange(x, r, pitch) for j in np.arange(y, b, pitch))
    else:
        curve = g.LineString(fence).offset_curve(offset)
        if curve.length/pitch > 50000:
            raise ToolInputError("Increase pitch.")
        points = (curve.interpolate(d) for d in np.arange(0, curve.length, pitch))
    vias = [dict(net=net, x=p.x, y=p.y, diameter=diameter, drill=drill) for p in points if region.covers(p)]
    if not vias:
        raise ToolInputError("No suitable via sites.")
    copper.add_tracks_vias(path, vias=vias)
    return dict(count=len(vias), sites=vias[:200])


def ground(path, net, layers, pitch):
    api, pcb = pcb_file._pcbnew(), pcb_file.load(path)
    existing = [layer for layer in layers if any(z.GetNetname() == net and
                z.GetLayerSet().Contains(copper._layer_id(api, pcb, layer)) for z in pcb.Zones())]
    for layer in layers:
        if layer not in existing:
            copper.add_zone(path, net, [layer], inset=.3, remove_islands="always")
    copper.fill_zones(path)
    result = holes(path, net, pitch) if pitch else {}
    copper.fill_zones(path)
    return dict(existing=existing, stitching=result)


def route_pair(path, positive_net, negative_net, layer, width, gap, centerline):
    positive(width, gap)
    if positive_net == negative_net:
        raise ToolInputError("Choose distinct nets.")
    pcb = pcb_file.load(path)
    names = [positive_net, negative_net]
    pads = [sorted(xy(p.GetPosition()) for fp in pcb.GetFootprints() for p in fp.Pads()
                   if p.GetNetname() == n) for n in names]
    if not centerline:
        if any(len(row) != 2 for row in pads):
            raise ToolInputError("Supply a centerline for non-point-to-point nets.")
        a, b = pads
        if math.dist(a[0], b[1]) < math.dist(a[0], b[0]):
            b.reverse()
        starts, ends = map(np.array, zip(a, b))
        centerline = [starts.mean(axis=0), ends.mean(axis=0)]
        dx, dy = centerline[1]-centerline[0]
        sx, sy = starts[0]-starts[1]
        if dx*sy-dy*sx < 0:
            names.reverse()
    elif all(len(row) == 2 for row in pads):
        start, end = centerline[0], centerline[-1]
        for pair in pads:
            if math.dist(pair[0], end)+math.dist(pair[1], start) < math.dist(pair[0], start)+math.dist(pair[1], end):
                pair.reverse()
        a, b = pads
        # The positive offset is left of the first segment in guide order.
        dx, dy = np.subtract(centerline[1], start)
        sx, sy = np.subtract(a[0], b[0])
        if dx*sy-dy*sx < 0:
            names.reverse()
    else:
        pads = None
    curve = g.LineString(centerline)
    tracks = []
    for n, sign in zip(names, (1, -1)):
        line = curve.offset_curve(sign*(width+gap)/2, join_style="mitre")
        if line.is_empty or line.geom_type != "LineString" or not line.is_simple:
            raise ToolInputError("Invalid pair geometry.")
        points = list(line.coords)
        if pads:
            pair = a if n == positive_net else b
            points = [pair[0], *points, pair[1]]
            points = [p for i, p in enumerate(points) if not i or math.dist(p, points[i-1]) > .00001]
        tracks.append(dict(net=n, layer=layer, points=points, width=width))
    copper.add_tracks_vias(path, tracks=tracks)
    return {"tracks": tracks}


def test_sites(path, nets):
    api, pcb = pcb_file._pcbnew(), pcb_file.load(path)
    used = set(board_edit._by_reference(pcb))
    boxes = [g.box(*board_edit._box(fp)) for fp in pcb.GetFootprints()]
    sites = []
    for net in dict.fromkeys(nets):
        candidates = sorted((t for t in pcb.GetTracks() if t.GetLayer() == api.F_Cu
                             and t.GetNetname() == net and not isinstance(t, (api.PCB_VIA, api.PCB_ARC))),
                            key=lambda t: -t.GetLength())
        for track in candidates:
            line = g.LineString([xy(track.GetStart()), xy(track.GetEnd())])
            point = line.interpolate(.5, normalized=True)
            if line.length >= 1 and all(point.distance(box) > .75 for box in boxes):
                index = 1
                while f"TP{index}" in used:
                    index += 1
                ref = f"TP{index}"
                used.add(ref)
                sites.append(dict(reference=ref, net=net, x=point.x, y=point.y))
                boxes.append(point.buffer(.5))
                break
        else:
            raise ToolInputError(f"No free front track midpoint for {net}. Supply a site.")
    return sites


def test_points(install, path, sites, lib_id):
    for site in sites:
        ref = site["reference"]
        board_edit.add_footprint(install, path, lib_id, ref, site["x"], site["y"], test_net=site["net"])
    return {"sites": sites}


def geometry(api, pcb, name, lid):
    shapes = [plane(api, pcb, name, lid)]
    for fp in pcb.GetFootprints():
        for p in fp.Pads():
            if p.GetNetname() == name and p.IsOnLayer(lid):
                b = p.GetBoundingBox()
                shapes.append(g.box(b.GetLeft()/1e6, b.GetTop()/1e6, b.GetRight()/1e6, b.GetBottom()/1e6))
    for t in pcb.GetTracks():
        if t.GetNetname() == name and t.IsOnLayer(lid) and isinstance(t, api.PCB_VIA):
            shapes.append(g.Point(xy(t.GetPosition())).buffer(t.GetWidth(lid)/2e6))
    for _, layer, line, width in lr.tracks(api, pcb, [name]):
        if layer == lid:
            shapes.append(line.buffer(width/2))
    result = g.union_all(shapes)
    if result.is_empty:
        raise ToolInputError(f"No copper for {name} on this layer.")
    return result


def clearance(board, a, b, layer, air, surface):
    positive(air, surface)
    with pcb_file._LOCK:
        api, pcb = pcb_file._pcbnew(), pcb_file.load(board)
        lid = copper._layer_id(api, pcb, layer)
        if a == b or lid not in (api.F_Cu, api.B_Cu):
            raise ToolInputError("Choose different nets on one outer layer.")
        d = geometry(api, pcb, a, lid).distance(geometry(api, pcb, b, lid))
    return dict(planar_mm=d, air_margin_mm=d-air, surface_margin_mm=d-surface,
                review_required=d < max(air, surface),
                scope="Same-face planar screen, pad boxes. No credit for slots, barriers or coating.")


def thermal(board, loads, ambient, step, conductance, convection):
    positive(step, conductance, convection)
    with pcb_file._LOCK:
        api, pcb = pcb_file._pcbnew(), pcb_file.load(board)
        poly = api.SHAPE_POLY_SET()
        if not pcb.GetBoardPolygonOutlines(poly, True):
            raise ToolInputError("Invalid outline.")
        area = lr.polygon(api, poly)
        parts = lr.components(pcb)
    x, y, r, b = area.bounds
    if (1+(r-x)/step)*(1+(b-y)/step) > 25000:
        raise ToolInputError("Increase thermal cell pitch.")
    xx, yy = np.meshgrid(np.arange(x+step/2, r, step), np.arange(y+step/2, b, step))
    valid = g.contains_xy(area, xx, yy)
    if not valid.any():
        raise ToolInputError("Reduce cell pitch.")
    power = np.zeros_like(xx)
    for ref, watts in loads.items():
        if ref not in parts:
            raise ToolInputError(f"Unknown or ambiguous footprint: {ref}")
        if not math.isfinite(watts) or watts < 0:
            raise ToolInputError("Use finite, nonnegative watts.")
        (px, py), box, _, _ = parts[ref]
        cells = valid & g.contains_xy(box, xx, yy)
        if not cells.any():
            d = np.where(valid, (xx-px)**2+(yy-py)**2, np.inf)
            cells = d == d.min()
        power[cells] += watts/cells.sum()
    loss = 2*convection*(step/1000)**2
    rise = np.where(valid, power.sum()/(valid.sum()*loss), 0.)
    def neighbors(m):
        p = np.pad(m.astype(float), 1)
        return p[1:-1,:-2]+p[1:-1,2:]+p[:-2,1:-1]+p[2:,1:-1]
    denom = loss+conductance*neighbors(valid)
    for _ in range(3000):
        smooth = np.where(valid, (power+conductance*neighbors(rise))/denom, 0)
        delta = np.max(abs(smooth-rise))
        rise = (smooth+rise)/2
        if delta < .0001:
            break
    return dict(peak_c=ambient+rise.max(), converged=bool(delta < .0001), pitch_mm=step,
                origin_mm=[x+step/2, y+step/2], temperatures_c=np.where(valid, np.round(ambient+rise, 2), None).tolist())
