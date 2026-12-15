"""Recover Altium body geometry omitted by the KiCad board reader."""
from __future__ import annotations

import math
import re
import statistics
import struct
import zlib
from collections import Counter, defaultdict
from pathlib import PureWindowsPath

from . import board, records


def bodies(data):
    pos = 0
    while pos < len(data):
        kind, length = struct.unpack_from("<BI", data, pos)
        pos += 5
        raw = data[pos:pos + length]
        pos += length
        if kind != 12 or len(raw) != length:
            raise ValueError("Invalid ComponentBodies6 frame")
        owner = struct.unpack_from("<H", raw, 7)[0]
        end = 22 + struct.unpack_from("<I", raw, 18)[0]
        props = records.Record.from_text(records._decode(raw[22:end]))
        count = struct.unpack_from("<I", raw, end)[0]
        if len(raw) != end + 4 + 16 * count:
            raise ValueError("Invalid body outline size")
        xy = [(x * 2.54e-6, y * 2.54e-6) for x, y in struct.iter_unpack("<dd", raw[end + 4:])]
        yield owner, props, xy


def mm(row, key):
    value = records._distance_mm(row.text(key, "0mil"))
    if value is None or not math.isfinite(value):
        raise ValueError("Invalid body dimension " + key)
    return value


def local(x, y, part, angle, bottom):
    """Undo footprint placement in the right-handed 3D coordinate system."""
    a = math.radians(angle)
    dx, dy = x - part.x_mm, y - part.y_mm
    u = dx * math.cos(a) + dy * math.sin(a)
    v = dy * math.cos(a) - dx * math.sin(a)
    return u, -v if bottom else v


def shape(row, xy, part, angle, bottom):
    kind = row.text("MODEL.MODELTYPE")
    if row.float("MODEL.3D.ROTX") or row.float("MODEL.3D.ROTY"):
        raise ValueError("Tilted native body")
    if kind == "2":
        x, y = mm(row, "MODEL.2D.X"), mm(row, "MODEL.2D.Y")
        radius = mm(row, "MODEL.CYLINDER.RADIUS")
        lo = mm(row, "MODEL.3D.DZ") if "MODEL.3D.DZ" in row else mm(row, "STANDOFFHEIGHT")
        hi = lo + mm(row, "MODEL.CYLINDER.HEIGHT")
        xy = [(x + radius * math.cos(i * math.tau / 96),
               y + radius * math.sin(i * math.tau / 96)) for i in range(96)]
    elif kind == "0":
        # The profile is already transformed into board coordinates.
        lo, hi = mm(row, "STANDOFFHEIGHT"), mm(row, "OVERALLHEIGHT")
    else:
        raise ValueError("Unsupported native model " + kind)
    if bool(row.int("BODYPROJECTION")) != bottom:
        lo, hi = -hi, -lo
    points = []
    for x, y in xy:
        uv = local(x, y, part, angle, bottom)
        if not points or uv != points[-1]:
            points.append(uv)
    if points and points[0] == points[-1]:
        points.pop()
    n = len(points)
    area = sum(x * points[(i+1) % n][1] - y * points[(i+1) % n][0]
               for i, (x, y) in enumerate(points))
    if n < 3 or not area or hi <= lo:
        raise ValueError("Degenerate body")
    if area < 0:
        points.reverse()
    # KiCad reads VRML coordinates in tenths of an inch.
    vertices = ", ".join(f"{x/2.54:.8g} {y/2.54:.8g} {z/2.54:.8g}"
                         for z in (lo, hi) for x, y in points)
    faces = [range(n-1, -1, -1), range(n, 2*n)]
    for i in range(n):
        j = (i+1) % n
        faces.append((i, j, j+n, i+n))
    indices = ", ".join(" ".join(map(str, face)) + " -1" for face in faces)
    rgb = row.int("BODYCOLOR3D", 0x888888)
    color = " ".join(f"{((rgb >> shift) & 255)/255:.5f}" for shift in (0, 8, 16))
    alpha = row.float("BODYOPACITY3D", 1)
    return (f"Shape {{ appearance Appearance {{ material Material {{ diffuseColor {color} "
            f"transparency {1-alpha:.5f} }} }} geometry IndexedFaceSet {{ convex FALSE "
            f"coord Coordinate {{ point [ {vertices} ] }} coordIndex [ {indices} ] }} }}\n")


def model(filename, dz=0, rotation=(0, 0, 0)):
    angles = " ".join(str(-a) for a in rotation)
    return ('(model "$' + '{KIPRJMOD}/' + filename + '" '
            f'(offset (xyz 0 0 {dz})) (scale (xyz 1 1 1)) (rotate (xyz {angles})))')


def independent(ole, row, out, number, offset):
    table = records._pcb_rows(ole.openstream("Models/Data").read())
    source = next(m for m in table if m.text("ID") == row.text("MODELID"))
    if row.text("MODEL.MODELTYPE", "1") != "1":
        raise ValueError("Independent non-STEP body")
    data = zlib.decompress(ole.openstream(f"Models/{source.index}").read())
    if not data.lstrip().startswith(b"ISO-10303-21"):
        raise ValueError("Unsupported independent model format")
    stem = re.sub(r"[^a-zA-Z0-9 _.-]", "_", PureWindowsPath(source.text("NAME")).stem)
    filename = f"Mechanical_{number}_{stem}.step"
    (out / filename).write_bytes(data)
    if len(offset) != 2:
        raise ValueError("No reference for independent model placement")
    x = mm(row, "MODEL.2D.X") + offset[0]
    y = offset[1] - mm(row, "MODEL.2D.Y")
    angles = [row.float("MODEL.3D.ROT" + k) for k in "XYZ"]
    if row.int("BODYPROJECTION"):
        raise ValueError("Back-side mechanical STEP")
    node = model(filename, mm(row, "MODEL.3D.DZ"), angles)
    block = (f'\n\t(footprint "Mechanical_{number}" (layer "F.Cu") (at {x:.6f} {y:.6f}) '
             f'(property "Reference" "MECH{number}" (at 0 0) (layer "F.SilkS") (hide yes)) '
             f'(attr board_only exclude_from_pos_files exclude_from_bom) {node})\n')
    return block, dict(file=filename, xy_mm=[x, y], dz_mm=mm(row, "MODEL.3D.DZ"), rotation_deg=angles)


def recover(source, text, joins, out, name):
    problems = []
    summary = {"losses": problems, "independent": []}
    try:
        with records._ole(source) as ole:
            if not ole.exists("ComponentBodies6/Data"):
                if ole.exists("ShapeBasedComponentBodies6/Data") and ole.get_size("ShapeBasedComponentBodies6/Data"):
                    problems.append({"reason": "Only shape-based bodies available"})
                return text, summary
            return _recover(ole, text, joins, out, name, summary), summary
    except Exception as exc:
        problems.append({"reason": str(exc)})
        return text, summary


def _recover(ole, text, joins, out, name, summary):
    parts = {p.index: (fp, p) for fp, p in joins if p}
    offsets = [(fp.x - p.x_mm, fp.y + p.y_mm) for fp, p in parts.values()]
    origin = tuple(statistics.median(axis) for axis in zip(*offsets))
    grouped = defaultdict(list)
    for index, row, xy in bodies(ole.openstream("ComponentBodies6/Data").read()):
        grouped[index].append((row, xy))
    total = sum(len(items) for items in grouped.values())
    summary["source_bodies"] = total
    for table in ("ComponentBodies6", "ShapeBasedComponentBodies6"):
        if ole.exists(table + "/Header"):
            declared = int.from_bytes(ole.openstream(table + "/Header").read(4), "little")
            if declared and declared != total:
                summary["losses"].append({"table": table, "declared": declared, "decoded": total})
    free = grouped.pop(65535, [])
    losses = summary["losses"]
    counts = Counter()
    changes = {}
    covered = set()
    embedded = set(re.findall(r'\(name "([^"]+)"\)\s+\(type model\)\s+\(data \|', text))
    step_names = {}
    if ole.exists("Models/Data"):
        step_names = {r.text("ID"): PureWindowsPath(r.text("NAME")).name
                      for r in records._pcb_rows(ole.openstream("Models/Data").read())}
    blocks = board.footprints(text)
    for index, items in grouped.items():
        if index not in parts:
            losses.append({"owner": index, "reason": "No matching footprint"})
            continue
        fp, part = parts[index]
        current = blocks[fp.index]
        block = text[current.start:current.end]
        at = board._AT.search(block)
        angle = float(at[3] or 0)
        bottom = '(layer "B.Cu")' in block[:at.start()]
        shapes = []
        expected = []
        for row, xy in items:
            kind = row.text("MODEL.MODELTYPE")
            if kind == "1":
                expected.append(step_names.get(row.text("MODELID"), row.text("MODELID")))
                continue
            try:
                shapes.append(shape(row, xy, part, angle, bottom))
                counts["cylinders" if kind == "2" else "extrusions"] += 1
            except ValueError as exc:
                losses.append({"ref": fp.ref, "reason": str(exc)})
        if expected:
            counts["step_footprints"] += 1
            counts["step_instances"] += len(expected)
            actual = re.findall(r'\(model "kicad-embed://([^"]+)"', block)
            missing = Counter(expected) - Counter(n for n in actual if n in embedded)
            if missing:
                losses.append({"ref": fp.ref, "missing_step": list(missing.elements())})
            else:
                covered.add(index)
        if shapes:
            counts["native_footprints"] += 1
            counts["native_only"] += int(not expected)
            filename = f"token/Altium_body_{index}.wrl"
            (out / filename).parent.mkdir(exist_ok=True)
            (out / filename).write_text("#VRML V2.0 utf8\n" + "".join(shapes), encoding="ascii")
            pos = current.start + block.rindex(")")
            changes[pos] = "\t" + model(filename) + "\n\t"
            covered.add(index)
    for pos in sorted(changes, reverse=True):
        text = text[:pos] + changes[pos] + text[pos:]
    for index in grouped.keys() & covered:
        if not any(row.text("MODEL.MODELTYPE") != "1" for row, _ in grouped[index]):
            continue
        filename = f"token/Altium_body_{index}.wrl"
        if model(filename) not in text or not (out / filename).is_file():
            losses.append({"owner": index, "reason": "Native model link missing"})
    carriers = []
    for number, (row, _) in enumerate(free, 1):
        try:
            block, info = independent(ole, row, out, number, origin)
            carriers.append(block)
            summary["independent"].append(info)
        except Exception as exc:
            losses.append({"independent": number, "reason": str(exc)})
    if carriers:
        assembly = out / (name + "_assembly.kicad_pcb")
        assembly.write_text(text[:text.rindex(")")] + "".join(carriers) + ")\n", encoding="utf8")
        summary["assembly"] = str(assembly)
    summary.update(counts)
    summary.update(source_with_body=len(grouped), without_source_body=len(joins)-len(grouped),
                   recovered_footprints=len(covered), source_independent=len(free))
    return text
