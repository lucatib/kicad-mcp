"""Ordered fixture and flying-probe placement on a staged KiCad board."""
from collections import defaultdict
from math import ceil, dist

import shapely as g

from . import board_edit as be, copper, layout_review as lr, pcb_engineering as pe, pcb_file
from .errors import ToolInputError


def sample(line):
    count = min(100, max(1, ceil(line.length / .5)))
    for i in sorted(range(count), key=lambda k: abs(k + .5 - count / 2)):
        yield line.interpolate((i + .5) / count, normalized=True)


def place(install, path, nets, diameter, pitch, edge, gap, clearance, vias,
          flying, allow_top, probe_gap, probe_edge, probe_pitch):
    pe.positive(probe_gap, probe_edge, probe_pitch)
    probe_pitch = max(probe_pitch, diameter + clearance)
    result = _stage(install, path, nets, diameter, pitch, edge, gap, clearance, vias)
    result.update(bed_of_nails=result["covered"], bottom_flying=0, top_flying=0,
                  top_suggestions=[], probe_pitch_mm=probe_pitch,
                  probe_gap_mm=probe_gap, probe_edge_mm=probe_edge)
    for top in (False, True):
        remaining = [row["net"] for row in result["uncovered"]]
        if not remaining or (not top and not flying):
            continue
        suggestion = top and not allow_top
        extra = _stage(install, path, remaining, diameter, probe_pitch, probe_edge,
                       probe_gap, clearance, vias and not top, top=top,
                       flying=True, suggest=suggestion,
                       prior=[] if top else result["sites"])
        if suggestion:
            result["top_suggestions"] = extra["sites"]
            break
        result["sites"].extend(extra["sites"])
        result["uncovered"] = extra["uncovered"]
        result["top_flying" if top else "bottom_flying"] = extra["covered"]
        for key in ("added", "covered", "vias"):
            result[key] += extra[key]
    result["complete"] = not result["uncovered"]
    result["coverage_percent"] = 100 * result["covered"] / result["total"]
    result["publishable"] = bool(result["added"]) and result["complete"]
    return result


def _stage(install, path, nets, diameter, pitch, edge, gap, clearance, vias,
           *, top=False, flying=False, suggest=False, prior=()):
    pe.positive(diameter, pitch, edge, gap, clearance)
    if diameter not in (1, 1.5, 2, 2.5, 3, 4) or pitch < diameter + clearance:
        raise ToolInputError("Choose a standard pad diameter and pitch >= diameter + clearance.")
    api, pcb = pcb_file._pcbnew(), pcb_file.load(path)
    layer_id = api.F_Cu if top else api.B_Cu
    mask, paste = (api.F_Mask, api.F_Paste) if top else (api.B_Mask, api.B_Paste)
    all_nets = {str(n.GetNetname()) for n in pcb.GetNetsByNetcode().values()
                if n.GetNetCode() > 0 and n.GetNetname()}
    excluded = sorted(n for n in all_nets if n.startswith("unconnected-"))
    targets = set(nets) if nets is not None else all_nets.difference(excluded)
    if not targets or targets - all_nets:
        raise ToolInputError(f"Empty selection or unknown nets: {sorted(targets - all_nets)}")
    radius = diameter / 2
    _, area = lr.layout(path)
    inner = area.buffer(-edge)
    obstacles, owners, bodies = [], [], []
    candidates = defaultdict(list)
    used = set()

    def block(shape, net=None):
        obstacles.append(shape)
        owners.append(net)

    silk = api.F_SilkS if top else api.B_SilkS

    def avoid_silk(items):
        for item in items:
            if item.IsOnLayer(silk) and (not hasattr(item, "IsVisible") or item.IsVisible()):
                box = item.GetBoundingBox()
                block(g.box(box.GetLeft()/1e6, box.GetTop()/1e6,
                            box.GetRight()/1e6, box.GetBottom()/1e6).buffer(.4))

    avoid_silk(pcb.GetDrawings())
    for fp in pcb.GetFootprints():
        ref = fp.GetReference()
        used.add(ref)
        pads = list(fp.Pads())
        on_side = fp.IsFlipped() != top
        tp = ref.startswith("TP") and len(pads) == 1 and on_side
        if not tp:
            avoid_silk([*fp.GraphicalItems(), *fp.GetFields()])
        if on_side and not tp:
            bodies.append(g.box(*be._box(fp)))
        for pad in pads:
            box = pad.GetBoundingBox()
            shape = g.box(box.GetLeft()/1e6, box.GetTop()/1e6,
                          box.GetRight()/1e6, box.GetBottom()/1e6)
            if pad.IsOnLayer(layer_id):
                if (tp and pad.IsOnLayer(mask) and not pad.IsOnLayer(paste)
                        and pad.GetAttribute() == api.PAD_ATTRIB_SMD
                        and pad.GetShape(layer_id) == api.PAD_SHAPE_CIRCLE
                        and pad.GetSize(layer_id).x >= diameter*1e6):
                    candidates[pad.GetNetname()].append((0, g.Point(lr.xy(pad.GetPosition())), ref))
                    block(shape, pad.GetNetname())
                else:
                    block(shape)
            elif vias:
                block(shape, "__top_pad__")
    bodies = g.union_all(bodies)
    layers = {lid: lid for lid in pcb.GetEnabledLayers().CuStack() if vias or lid == layer_id}
    for graphic in be._graphic_obstacles(api, pcb, layers):
        shell, *holes = graphic.geometry
        block(g.Polygon(shell, holes).buffer(0), None if layer_id in graphic.layers else "__top_pad__")
    ends = []
    for t in pcb.GetTracks():
        if vias and not isinstance(t, api.PCB_VIA):
            ends.extend(g.Point(lr.xy(p)) for p in (t.GetStart(), t.GetEnd()))
        if isinstance(t, api.PCB_VIA):
            block(g.Point(lr.xy(t.GetPosition())).buffer(max(t.GetWidth(api.F_Cu), t.GetWidth(api.B_Cu))/2e6))
    for net, layer, line, width in lr.tracks(api, pcb, all_nets | {""}):
        if layer == layer_id or vias:
            block(line.buffer(width/2), net if layer == layer_id else (net, layer))
        if net in targets and (layer == layer_id or (vias and layer == api.F_Cu)):
            candidates[net].extend((1 if layer == layer_id else 3, p, None) for p in sample(line))
    for z in pcb.Zones():
        if z.HasFilledPolysForLayer(layer_id):
            region = lr.polygon(api, z.GetFilledPolysList(layer_id))
            net = z.GetNetname()
            if net in targets and not region.is_empty:
                safe = region.intersection(inner).buffer(-radius)
                if not safe.is_empty:
                    candidates[net].append((2, safe.representative_point(), None))
                    x, y, right, bottom = safe.bounds
                    step = max(pitch, (right-x)/40, (bottom-y)/40)
                    for i in range(ceil((right-x)/step)):
                        for j in range(ceil((bottom-y)/step)):
                            p = g.Point(x+(i+.5)*step, y+(j+.5)*step)
                            if safe.covers(p):
                                candidates[net].append((2, p, None))
    endpoints = g.STRtree(ends)
    tree = g.STRtree(obstacles)

    def clear(shape, net, through=False):
        for i in tree.query(shape, predicate="dwithin", distance=clearance):
            owner = owners[i]
            if owner == net or (isinstance(owner, tuple) and (not through or owner[0] == net)):
                continue
            if owner == "__top_pad__" and not through:
                continue
            return False
        return True

    sites, missing, routes, holes, reserved = [], [], [], [], []
    next_id = 1
    def choose(net):
        size, drill, width = pe.dimensions(pcb, net)
        for kind, source, ref in sorted(candidates[net], key=lambda c: c[0]):
            if kind == 3:
                via = source.buffer(size/2)
                if any(source.distance(ends[i]) > 1e-6 for i in
                       endpoints.query(source, predicate="dwithin", distance=size/2)):
                    continue
                if not inner.covers(via) or not clear(via, net, True):
                    continue
                offsets = [(1, 0), (-1, 0), (0, 1), (0, -1)]
            else:
                offsets = [(0, 0)]
            for dx, dy in offsets:
                point = g.Point(source.x+dx*(radius+size/2+.4), source.y+dy*(radius+size/2+.4))
                disk = point.buffer(radius)
                if not inner.covers(disk) or (not bodies.is_empty and disk.distance(bodies) < gap):
                    continue
                if any(dist((point.x, point.y), (s["x"], s["y"])) < (pitch if ref else max(pitch, diameter+1))
                       for group in (prior, sites) for s in group):
                    continue
                shape = disk
                if kind == 3:
                    shape = disk.union(via).union(g.LineString([source, point]).buffer(width/2))
                if not clear(shape, net) or any(shape.distance(prev) < clearance for prev in reserved):
                    continue
                reserved.append(shape)
                return kind, point, ref, source

    order = sorted(targets, key=lambda n: (not any(k == 0 for k, _, _ in candidates[n]),
                                            len(candidates[n]), n))
    for net in order:
        match = choose(net)
        if not match:
            missing.append(dict(net=net, reason="spacing or clearance" if candidates[net]
                                else "no candidate copper"))
            continue
        kind, point, ref, source = match
        if not ref:
            while f"TP{next_id}" in used:
                next_id += 1
            ref = f"TP{next_id}"
            used.add(ref)
        site = dict(reference=ref, net=net, x=round(point.x, 6), y=round(point.y, 6),
                    side="top" if top else "bottom", method=("existing", "track", "zone", "via")[kind],
                    probe="flying" if flying else "bed_of_nails")
        if kind == 3:
            size, drill, width = pe.dimensions(pcb, net)
            site["via"] = [source.x, source.y]
            routes.append(dict(net=net, layer="B.Cu", points=[site["via"], [point.x, point.y]], width=width))
            holes.append(dict(net=net, x=source.x, y=source.y, diameter=size, drill=drill))
        sites.append(site)

    new = [s for s in sites if s["method"] != "existing"]
    if new and not suggest:
        index = be.FootprintIndex(install, be.hierarchy.find_project_dir(path) or path.parent)
        lib = f"TestPoint:TestPoint_Pad_D{diameter:.1f}mm"
        for site in new:
            fp = be._load_library_footprint(api, index, lib)
            if fp is None:
                raise ToolInputError(f"Missing library footprint {lib}.")
            pcb.Add(fp)
            fp.SetReference(site["reference"])
            fp.Reference().SetVisible(False)
            fp.Value().SetVisible(False)
            fp.SetAttributes(fp.GetAttributes() | api.FP_BOARD_ONLY | api.FP_EXCLUDE_FROM_BOM
                             | api.FP_EXCLUDE_FROM_POS_FILES)
            fp.SetLayerAndFlip(layer_id)
            fp.SetPosition(be._pt(api, site["x"], site["y"]))
            pad, = fp.Pads()
            if not pad.IsOnLayer(mask) or pad.IsOnLayer(paste):
                raise ToolInputError("Expected exposed test pad without paste.")
            pad.SetNet(pcb.FindNet(site["net"]))
        be._save(api, pcb, path)
        if holes:
            copper.add_tracks_vias(path, routes, holes)
    return dict(sites=sites, uncovered=missing, total=len(targets), covered=len(sites),
                coverage_percent=100*len(sites)/len(targets), complete=not missing,
                excluded_nc=sorted(set(excluded)-targets), added=len(new), vias=len(holes),
                publishable=bool(new) and not missing,
                diameter_mm=diameter, pitch_mm=pitch, edge_mm=edge, component_gap_mm=gap)
