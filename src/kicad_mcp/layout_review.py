"""Translation-only layout proposals and saved copper geometry checks."""
from collections import Counter, defaultdict
from itertools import combinations
from math import dist, isfinite

import numpy as np
import shapely as geo
from shapely.affinity import translate

from . import board_edit, pcb_file
from .errors import ToolInputError


def xy(point):
    return point.x / 1e6, point.y / 1e6


def polygon(api, polys):
    return geo.union_all([geo.Polygon(shell, holes).buffer(0)
                          for shell, *holes in board_edit._poly_contours(api, polys)])


def identified(pcb):
    """Keep ambiguous footprints as immovable obstacles, never as move targets."""
    fps = list(pcb.GetFootprints())
    counts = Counter(fp.GetReference() for fp in fps)
    used = set(counts)
    for i, fp in enumerate(fps):
        ref = fp.GetReference()
        if not ref.strip() or counts[ref] > 1:
            ref = f"{ref or '?'}@{i}"
            while ref in used:
                ref += "@"
            used.add(ref)
        yield ref, fp


class Components(dict):
    """Placement tuples plus the actual occupied polygons on each face."""

    def __init__(self):
        super().__init__()
        self.faces = {}


def components(pcb):
    api = pcb_file._pcbnew()
    parts = Components()
    for ref, fp in identified(pcb):
        locked = fp.IsLocked() or ref != fp.GetReference()
        fp.BuildCourtyardCaches()
        faces = {}
        for back, layer in enumerate((api.F_CrtYd, api.B_CrtYd)):
            shape = polygon(api, fp.GetCourtyard(layer))
            if not shape.is_empty:
                faces[back] = shape
        if not faces:
            faces[fp.IsFlipped()] = geo.box(*board_edit._box(fp))
        parts.faces[ref] = faces
        parts[ref] = (xy(fp.GetPosition()), geo.union_all(list(faces.values())), locked,
                      [(p.GetNetname(), xy(p.GetPosition())) for p in fp.Pads() if p.GetNetname()])
    return parts


def layout(board):
    with pcb_file._LOCK:
        api = pcb_file._pcbnew()
        pcb = pcb_file.load(board)
        outlines = api.SHAPE_POLY_SET()
        if not pcb.GetBoardPolygonOutlines(outlines, True):
            raise ToolInputError("Fix the board outline first.")
        area = polygon(api, outlines)
        for z in pcb.Zones():
            if z.GetIsRuleArea() and (z.GetDoNotAllowFootprints() or z.GetDoNotAllowPads()):
                area = area.difference(polygon(api, z.Outline()))
        if area.is_empty:
            raise ToolInputError("No placement area.")
        return components(pcb), area


def metrics(parts, area, moves, gap):
    offsets = {}
    for row in moves:
        ref = row["reference"]
        if ref not in parts or ref in offsets or set(row) != {"reference", "x", "y"}:
            raise ToolInputError("Use one reference,x,y translation per known footprint.")
        (x, y), _, locked, _ = parts[ref]
        dx, dy = row["x"] - x, row["y"] - y
        if locked or not all(map(isfinite, (dx, dy))):
            raise ToolInputError(f"Invalid move or locked footprint: {ref}")
        offsets[ref] = dx, dy
    boxes, nets, outside = {}, defaultdict(list), []
    faces = getattr(parts, "faces", {})
    for ref, (_, box, _, pads) in parts.items():
        dx, dy = offsets.get(ref, (0, 0))
        boxes[ref] = {side: translate(shape, dx, dy)
                      for side, shape in faces.get(ref, {0: box}).items()}
        if not area.covers(translate(box, dx, dy).buffer(gap)):
            outside.append(ref)
        for net, (x, y) in pads:
            nets[net].append((x + dx, y + dy))
    def clash(a, b):
        for side in a.keys() & b.keys():
            if a[side].relate_pattern(b[side], "T********") or (gap and a[side].distance(b[side]) < gap):
                return True
        return False

    clashes = [(a, b) for a, b in combinations(boxes, 2) if clash(boxes[a], boxes[b])]
    length = sum(max(axis) - min(axis) for points in nets.values() for axis in zip(*points))
    return {"hpwl_mm": round(length, 4), "collisions": clashes, "outside_or_keepout": outside}


def propose(parts, area, fixed, grid, gap):
    if not isfinite(grid) or grid <= 0 or not isfinite(gap) or gap < 0 or set(fixed) - parts.keys():
        raise ToolInputError("Check fixed references, positive grid and nonnegative clearance.")
    x0, y0, x1, y1 = area.bounds
    if ((x1-x0)/grid+1)*((y1-y0)/grid+1) > 250000:
        raise ToolInputError("Use a coarser grid (maximum 250000 points).")
    xs, ys = (a.ravel() for a in np.meshgrid(np.arange(x0, x1, grid), np.arange(y0, y1, grid)))
    bounds = area.buffer(-gap)
    geo.prepare(bounds)
    occupied, anchors, moves, failed = [], defaultdict(list), [], []
    frozen = set(fixed) | {r for r, p in parts.items() if p[2]}

    def anchor(ref, dx, dy):
        _, box, _, pads = parts[ref]
        occupied.append(translate(box, dx, dy).bounds)
        for net, (x, y) in pads:
            if net.upper().split("/")[-1] not in {"GND", "VSS", "AGND", "DGND"}:
                anchors[net].append((x+dx, y+dy, ref))

    for ref in sorted(frozen):
        anchor(ref, 0, 0)
    for ref in sorted(parts.keys()-frozen, key=lambda r: (not r.startswith("J"), -parts[r][1].area, r)):
        (x, y), box, _, pads = parts[ref]
        l, t, r, b = box.bounds
        left, top, right, bottom = xs+l-x, ys+t-y, xs+r-x, ys+b-y
        valid = (left >= x0+gap) & (top >= y0+gap) & (right <= x1-gap) & (bottom <= y1-gap)
        for a, c, d, e in occupied:
            valid &= (right < a-gap) | (left > d+gap) | (bottom < c-gap) | (top > e+gap)
        score = 0.01*(abs(xs-(x0+x1)/2)+abs(ys-(y0+y1)/2))
        if ref.startswith("J"):
            score += 100*np.minimum.reduce([left-x0, top-y0, x1-right, y1-bottom])
        for net, (px, py) in pads:
            peers = anchors[net]
            for ax, ay, other in peers:
                weight = 10 if ref.startswith("C") and other.startswith("U") else 1
                score += weight*(abs(xs+px-x-ax)+abs(ys+py-y-ay))/len(peers)**2
        ids = np.flatnonzero(valid)
        for i in ids[np.argsort(score[ids], kind="stable")]:
            nx, ny = round(float(xs[i]), 6), round(float(ys[i]), 6)
            if bounds.covers(translate(box, nx-x, ny-y)):
                moves.append({"reference": ref, "x": nx, "y": ny})
                anchor(ref, nx-x, ny-y)
                break
        else:
            failed.append(ref)
            anchor(ref, 0, 0)
    after = metrics(parts, area, moves, gap)
    return placement_result(moves, failed, parts, area, gap, after)


def placement_result(moves, failed, original, area, gap, after):
    before = metrics(original, area, [], gap)
    complete = not (failed or after["collisions"] or after["outside_or_keepout"])
    result = dict(placements=moves, unplaced=failed, before=before, after=after, complete=complete)
    if after["hpwl_mm"] > before["hpwl_mm"]:
        result["reason"] = "Estimated wire length increased (HPWL)."
        # A newly synced board has overlapping or parked parts. Its HPWL is
        # not a feasible baseline. Extra margin alone does not justify a regression.
        physical = metrics(original, area, [], 0) if gap else before
        if not physical["collisions"] and all(area.covers(geo.Point(p[0])) for p in original.values()):
            result.update(placements=[], complete=False, after=before, rejected=after)
    return result



def decoupling(parts, supplies, ground, limit):
    caps = defaultdict(list)
    for ref, (_, _, _, pads) in parts.items():
        if ref.startswith("C") and any(net == ground for net, _ in pads):
            for net, point in pads:
                if net in supplies:
                    caps[net].append((ref, point))
    rows = []
    for ref, (_, _, _, pads) in parts.items():
        if not ref.startswith("U"):
            continue
        for net, pin in pads:
            if net in supplies:
                d, cap = min(((dist(pin, point), c) for c, point in caps[net]), default=(None, None))
                rows.append(dict(reference=ref, net=net, pin_mm=pin, capacitor=cap,
                                 distance_mm=d, within_limit=d is not None and d <= limit))
    return {"pins": rows, "flagged": sum(not r["within_limit"] for r in rows)}


def tracks(api, pcb, nets):
    for t in pcb.GetTracks():
        if t.GetNetname() not in nets or isinstance(t, api.PCB_VIA):
            continue
        if isinstance(t, api.PCB_ARC):
            c = np.array(xy(t.GetCenter()))
            a, mid, b = [np.array(xy(p))-c for p in (t.GetStart(), t.GetMid(), t.GetEnd())]
            start, middle, end = [np.arctan2(v[1], v[0]) for v in (a, mid, b)]
            sweep = (end-start) % (2*np.pi)
            if (middle-start) % (2*np.pi) > sweep:
                sweep -= 2*np.pi
            angles = np.linspace(start, start+sweep, max(3, int(abs(sweep)*60)+2))
            points = c + np.linalg.norm(a)*np.column_stack((np.cos(angles), np.sin(angles)))
            for p, q in zip(points, points[1:]):
                yield t.GetNetname(), t.GetLayer(), geo.LineString([p, q]), t.GetWidth()/1e6
            continue
        if t.GetLength():
            yield (t.GetNetname(), t.GetLayer(), geo.LineString([xy(t.GetStart()), xy(t.GetEnd())]),
                   t.GetWidth()/1e6)


def returns(board, nets, plane, ground):
    from .copper import _layer_id
    with pcb_file._LOCK:
        api, pcb = pcb_file._pcbnew(), pcb_file.load(board)
        layer = _layer_id(api, pcb, plane)
        fill = geo.union_all([polygon(api, z.GetFilledPolysList(layer)) for z in pcb.Zones()
                              if z.GetNetname() == ground and z.HasFilledPolysForLayer(layer)])
        if fill.is_empty:
            raise ToolInputError("No saved reference fill. Refill and save the board first.")
        gaps, seen = [], set()
        for net, lid, line, _ in tracks(api, pcb, nets):
            if lid == layer:
                continue
            seen.add(net)
            for segment in geo.get_parts(line.difference(fill)):
                if segment.length:
                    gaps.append(dict(net=net, layer=pcb.GetLayerName(lid), mm=segment.length,
                                     points=list(segment.coords)))
        return {"gaps": gaps, "not_analyzed": sorted(set(nets)-seen)}


def pair(rows, positive, negative, gap, tolerance, skew):
    if positive == negative or min(gap, tolerance, skew) < 0:
        raise ToolInputError("Choose distinct nets and nonnegative limits.")
    lengths, coupled, distances = {}, {}, []
    for net in (positive, negative):
        lengths[net] = coupled[net] = 0.
        for n, layer, line, width in rows:
            if n != net:
                continue
            lengths[net] += line.length
            direction = np.subtract(*line.coords)/line.length
            covered = []
            for other, lid, peer, w in rows:
                if other == n or lid != layer:
                    continue
                if abs(direction @ (np.subtract(*peer.coords)/peer.length)) < 0.99999:
                    continue
                a, b = sorted(line.project(geo.Point(p)) for p in peer.coords)
                if a == b:
                    continue
                spacing = line.distance(peer) - (width+w)/2
                distances.append(spacing)
                if abs(spacing-gap) <= tolerance:
                    covered.append(geo.LineString([(a, 0), (b, 0)]))
            coupled[net] += geo.union_all(covered).length
        if not lengths[net]:
            raise ToolInputError(f"No straight tracks for {net}.")
    delta = abs(lengths[positive]-lengths[negative])
    return {"length_mm": lengths, "coupled_mm": coupled, "skew_mm": delta,
            "minimum_parallel_gap_mm": min(distances, default=None), "skew_ok": delta <= skew,
            "uncoupled_mm": {n: lengths[n]-coupled[n] for n in lengths}}


def oriented(board, fixed, grid, gap, rotate, both):
    """Try alternative footprint orientations on independent native board objects."""
    original, area = layout(board)
    candidates = []
    with pcb_file._LOCK:
        for turn in ([0, 90, 180, 270] if rotate else [0]):
            api, pcb, _ = board_edit._open(board)
            faces, angles = {}, {}
            load = [0., 0.]
            for ref, fp in sorted(identified(pcb), key=lambda item: -original[item[0]][1].area):
                if not original[ref][2] and ref not in fixed:
                    if both and not fp.HasThroughHolePads():
                        fp.SetLayerAndFlip(api.B_Cu if load[0] > load[1] else api.F_Cu)
                    fp.SetOrientationDegrees(fp.GetOrientationDegrees()+turn)
                load[int(fp.IsFlipped())] += original[ref][1].area
                faces[ref] = "both" if fp.HasThroughHolePads() else ("back" if fp.IsFlipped() else "front")
                angles[ref] = fp.GetOrientationDegrees()
            parts = components(pcb)
            if both:
                front = {r: v for r, v in parts.items() if faces[r] != "back"}
                a = propose(front, area, set(fixed) & front.keys(), grid, gap)
                back = {r: v for r, v in parts.items() if faces[r] == "back"}
                moved = {m["reference"]: m for m in a["placements"]}
                for r, (pos, box, _, pads) in front.items():
                    if faces[r] == "both":
                        m = moved.get(r, dict(x=pos[0], y=pos[1]))
                        dx, dy = m["x"]-pos[0], m["y"]-pos[1]
                        back[r] = ((m["x"], m["y"]), translate(box, dx, dy), True,
                                   [(n, (x+dx, y+dy)) for n, (x, y) in pads])
                b = propose(back, area, set(fixed) & back.keys(), grid, gap)
                moves = a["placements"]+b["placements"]
                failed = a["unplaced"]+b["unplaced"]
            else:
                plan = propose(parts, area, fixed, grid, gap)
                if "rejected" in plan:
                    candidates.append(plan)
                    continue
                moves, failed = plan["placements"], plan["unplaced"]
            after = metrics(parts, area, moves, gap)
            for m in moves:
                ref = m["reference"]
                m["angle"] = angles[ref]
                if faces[ref] != "both":
                    m["side"] = faces[ref]
            candidates.append(placement_result(moves, failed, original, area, gap, after))
    return min(candidates, key=lambda p: (not p["complete"], len(p["unplaced"]), p["after"]["hpwl_mm"]))


def differential(board, positive, negative, gap, tolerance, skew):
    with pcb_file._LOCK:
        api, pcb = pcb_file._pcbnew(), pcb_file.load(board)
        nets = [positive, negative]
        rows = list(tracks(api, pcb, nets))
        result = pair(rows, positive, negative, gap, tolerance, skew)
        vertical = dict.fromkeys(nets, 0.)
        thickness = pcb.GetDesignSettings().GetBoardThickness()/1e6
        layers = list(pcb.GetEnabledLayers().CuStack())
        for via in pcb.GetTracks():
            if isinstance(via, api.PCB_VIA) and via.GetNetname() in nets:
                span = abs(layers.index(via.TopLayer())-layers.index(via.BottomLayer()))
                vertical[via.GetNetname()] += thickness*span/(len(layers)-1)
        total = {n: result["length_mm"][n]+vertical[n] for n in nets}
        delta = abs(total[positive]-total[negative])
        result.update(via_mm=vertical, total_mm=total, planar_skew_mm=result["skew_mm"],
                      skew_mm=delta, skew_ok=delta <= skew)
        return result
