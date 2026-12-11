"""Revision diff: what changed between two versions of a board or a schematic.

Structural: parts added, removed, renumbered, moved, revalued or given another
footprint; nets whose pins changed, renamed nets; per net track length and
vias; board size and layer count. Visual: both versions plotted on the same
page and overlaid, removed ink red, added ink green, unchanged grey, with the
changed areas listed in mm.

The old version is a file or folder, or a git revision of the new one's
repository (HEAD~1, a tag, a commit): the project folder at that revision is
extracted to a temporary folder, so a hierarchy diffs whole.
"""

from __future__ import annotations

import html
import io
import json
import shutil
import subprocess
import tarfile
import tempfile
from collections import defaultdict
from pathlib import Path

from . import cli as kcli
from . import fab, pcb_file
from .errors import ToolInputError

NM = 1e-6
MOVE_TOL = 0.01            # mm
ROT_TOL = 0.05             # degrees
LEN_TOL = 0.05             # mm


# --- inputs ------------------------------------------------------------------

def _git(cwd: Path, *args: str, binary: bool = False):
    r = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, timeout=120,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode != 0:
        raise ToolInputError(f"git {' '.join(args)} failed: {r.stderr.decode(errors='replace').strip()[:300]}",
                             remedy="Give the old version as a file path, or a revision that exists "
                                    "(git log lists them).")
    return r.stdout if binary else r.stdout.decode().strip()


def _from_git(new: Path, rev: str, into: Path) -> Path:
    """The file `new` as it was at `rev`, with its project folder beside it."""
    top = Path(_git(new.parent, "rev-parse", "--show-toplevel"))
    folder = new.parent.resolve().relative_to(top.resolve())
    data = _git(top, "archive", "--format=tar", rev, "--", str(folder) if str(folder) != "." else ".", binary=True)
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        tar.extractall(into, filter="data")
    old = into / folder / new.name
    if not old.is_file():
        raise ToolInputError(f"{new.name} does not exist at revision {rev}.",
                             remedy="Pick a revision where the file exists: git log -- " + new.name)
    return old


def _resolve(new: str | Path, old: str, tmp: Path) -> tuple[Path, Path, str]:
    n = Path(new).expanduser().resolve()
    if n.is_dir() or n.suffix == ".kicad_pro":
        folder = n if n.is_dir() else n.parent
        pros = sorted(folder.glob("*.kicad_pro")) if n.is_dir() else [n]
        if not pros:
            raise ToolInputError(f"No .kicad_pro in {folder}.", remedy="Pass the .kicad_pcb or .kicad_sch.")
        n = pros[0]
    if not n.exists():
        raise ToolInputError(f"{n} does not exist.")
    o = Path(old).expanduser()
    if o.exists():
        o = o.resolve()
        if o.is_dir():
            match = o / n.name
            if not match.exists():
                cands = sorted(o.glob("*" + n.suffix))
                if not cands:
                    raise ToolInputError(f"No {n.suffix} file in {o}.")
                match = cands[0]
            o = match
        label = o.parent.name + "/" + o.name
    else:
        o = _from_git(n, old, tmp)
        label = old
    return o, n, label


# --- board -------------------------------------------------------------------

def _board_facts(path: Path) -> dict:
    pcbnew = pcb_file._pcbnew()
    with pcb_file._LOCK:
        b = pcb_file.load(path)
        fps = {}
        for fp in b.GetFootprints():
            ref = str(fp.GetReference())
            path_key = fp.GetPath().AsString() if hasattr(fp, "GetPath") else ""
            pos = fp.GetPosition()
            fps[path_key or ref] = {
                "ref": ref, "value": str(fp.GetValue()), "footprint": str(fp.GetFPIDAsString()),
                "x": round(pos.x * NM, 4), "y": round(pos.y * NM, 4),
                "rot": round(fp.GetOrientationDegrees(), 3), "side": "B" if fp.IsFlipped() else "F",
            }
        nets: dict[str, dict] = defaultdict(lambda: {"length": 0.0, "vias": 0, "tracks": 0})
        for t in b.GetTracks():
            name = str(t.GetNetname())
            if t.Type() == pcbnew.PCB_VIA_T:
                nets[name]["vias"] += 1
            else:
                nets[name]["length"] += t.GetLength() * NM
                nets[name]["tracks"] += 1
        bb = b.GetBoardEdgesBoundingBox()
        facts = {
            "footprints": fps,
            "nets": {k: {**v, "length": round(v["length"], 3)} for k, v in nets.items()},
            "net_names": sorted(str(n.GetNetname()) for n in b.GetNetsByNetcode().values() if n.GetNetCode() > 0),
            "copper_layers": b.GetCopperLayerCount(),
            "size_mm": [round(bb.GetWidth() * NM, 3), round(bb.GetHeight() * NM, 3)],
            "bbox_mm": [bb.GetX() * NM, bb.GetY() * NM, bb.GetRight() * NM, bb.GetBottom() * NM],
            "zones": len(list(b.Zones())),
            "tracks": sum(v["tracks"] for v in nets.values()),
            "vias": sum(v["vias"] for v in nets.values()),
        }
    return facts


def diff_boards(old: dict, new: dict) -> dict:
    added = [new["footprints"][k] for k in new["footprints"] if k not in old["footprints"]]
    removed = [old["footprints"][k] for k in old["footprints"] if k not in new["footprints"]]
    renamed, moved, changed = [], [], []
    for k in old["footprints"].keys() & new["footprints"].keys():
        a, b = old["footprints"][k], new["footprints"][k]
        if a["ref"] != b["ref"]:
            renamed.append({"from": a["ref"], "to": b["ref"]})
        dx, dy = round(b["x"] - a["x"], 4), round(b["y"] - a["y"], 4)
        drot = round((b["rot"] - a["rot"] + 180) % 360 - 180, 3)
        if abs(dx) > MOVE_TOL or abs(dy) > MOVE_TOL or abs(drot) > ROT_TOL or a["side"] != b["side"]:
            m = {"ref": b["ref"], "from": [a["x"], a["y"]], "to": [b["x"], b["y"]]}
            if abs(drot) > ROT_TOL:
                m["rotation"] = [a["rot"], b["rot"]]
            if a["side"] != b["side"]:
                m["side"] = [a["side"], b["side"]]
            moved.append(m)
        for f in ("value", "footprint"):
            if a[f] != b[f]:
                changed.append({"ref": b["ref"], "field": f, "from": a[f], "to": b[f]})
    routing = []
    for name in sorted(set(old["nets"]) | set(new["nets"])):
        a = old["nets"].get(name, {"length": 0.0, "vias": 0})
        b = new["nets"].get(name, {"length": 0.0, "vias": 0})
        if abs(a["length"] - b["length"]) > LEN_TOL or a["vias"] != b["vias"]:
            routing.append({"net": name or "(no net)", "length_mm": [a["length"], b["length"]],
                            "vias": [a["vias"], b["vias"]]})
    key = lambda d: fab._ref_key(d.get("ref", d.get("to", "")))  # noqa: E731
    out = {
        "footprints_added": sorted(added, key=key), "footprints_removed": sorted(removed, key=key),
        "footprints_renumbered": renamed, "footprints_moved": sorted(moved, key=key),
        "footprints_changed": sorted(changed, key=key),
        "nets_added": sorted(set(new["net_names"]) - set(old["net_names"])),
        "nets_removed": sorted(set(old["net_names"]) - set(new["net_names"])),
        "routing_changed": routing,
        "totals": {k: [old[k], new[k]] for k in ("copper_layers", "size_mm", "zones", "tracks", "vias")},
    }
    out["changed"] = any(out[k] for k in out if k != "totals") or any(a != b for a, b in out["totals"].values())
    return out


# --- schematic ---------------------------------------------------------------

def _schematic_facts(install, path: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
        net = Path(tmp) / "n.xml"
        r = kcli.export_netlist(install, path, net, "kicadxml")
        if not net.is_file():
            raise ToolInputError(f"kicad-cli could not read {path}: {r['stderr'][:300]}")
        parsed = kcli.parse_kicadxml_netlist(net)
    comps = {c["reference"]: c for c in parsed["components"]}
    nets = {n["name"]: {(x["reference"], x["pin"]) for x in n["nodes"]} for n in parsed["nets"]}
    return {"components": comps, "nets": nets}


IGNORED_FIELDS = {"Reference", "Value", "Footprint", "Datasheet"}


def diff_schematics(old: dict, new: dict) -> dict:
    oc, nc = old["components"], new["components"]
    added = [{"ref": r, "value": nc[r]["value"], "footprint": nc[r]["footprint"]} for r in nc if r not in oc]
    removed = [{"ref": r, "value": oc[r]["value"], "footprint": oc[r]["footprint"]} for r in oc if r not in nc]
    changed = []
    for r in oc.keys() & nc.keys():
        a, b = oc[r], nc[r]
        for f in ("value", "footprint", "part"):
            if a.get(f) != b.get(f):
                changed.append({"ref": r, "field": f, "from": a.get(f), "to": b.get(f)})
        for f in sorted((set(a["fields"]) | set(b["fields"])) - IGNORED_FIELDS):
            if (a["fields"].get(f) or "") != (b["fields"].get(f) or ""):
                changed.append({"ref": r, "field": f, "from": a["fields"].get(f), "to": b["fields"].get(f)})

    on, nn = old["nets"], new["nets"]
    by_pins_old = {frozenset(p): n for n, p in on.items()}
    renamed = []
    for name, pins in nn.items():
        prev = by_pins_old.get(frozenset(pins))
        if prev is not None and prev != name and prev not in nn:
            renamed.append({"from": prev, "to": name})
    renamed_old = {r["from"] for r in renamed}
    renamed_new = {r["to"] for r in renamed}
    pin_old = {p: n for n, ps in on.items() for p in ps}
    pin_new = {p: n for n, ps in nn.items() for p in ps}
    moved_pins = []
    rename_map = {r["from"]: r["to"] for r in renamed}
    for p in sorted(pin_old.keys() & pin_new.keys(), key=lambda p: (fab._ref_key(p[0]), p[1])):
        a, b = pin_old[p], pin_new[p]
        if rename_map.get(a, a) != b:
            moved_pins.append({"pin": f"{p[0]}.{p[1]}", "from": a, "to": b})
    regrouped = []
    for name in sorted(set(on) & set(nn)):
        if on[name] != nn[name]:
            gained = sorted(f"{r}.{p}" for r, p in nn[name] - on[name] if r in oc)
            lost = sorted(f"{r}.{p}" for r, p in on[name] - nn[name] if r in nc)
            if gained or lost:
                regrouped.append({"net": name, "pins_added": gained, "pins_removed": lost})
    key = lambda d: fab._ref_key(d["ref"])  # noqa: E731
    out = {
        "components_added": sorted(added, key=key), "components_removed": sorted(removed, key=key),
        "components_changed": sorted(changed, key=key),
        "nets_added": sorted(set(nn) - set(on) - renamed_new),
        "nets_removed": sorted(set(on) - set(nn) - renamed_old),
        "nets_renamed": renamed, "nets_with_changed_pins": regrouped, "pins_moved_to_other_net": moved_pins,
    }
    out["changed"] = any(out.values())
    return out


# --- visual ------------------------------------------------------------------

def _raster(svg: Path, png: Path, dpi: float, crop_mm: tuple | None = None) -> bool:
    """Rasterise an SVG plotted in mm; `crop_mm` (x0, y0, x1, y1) keeps only that window of the page."""
    rsvg = shutil.which("rsvg-convert")
    if not rsvg:
        return False
    args = [rsvg, "-d", str(dpi), "-p", str(dpi)]
    if crop_mm:
        x0, y0, x1, y1 = crop_mm
        args += ["--left", f"{-x0}mm", "--top", f"{-y0}mm",
                 "--page-width", f"{x1 - x0}mm", "--page-height", f"{y1 - y0}mm"]
    r = subprocess.run([*args, "-o", str(png), str(svg)], capture_output=True, timeout=300,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return r.returncode == 0 and png.is_file()


def overlay(old_png: Path, new_png: Path, out_png: Path, mm_per_px: float,
            origin_mm: tuple[float, float] = (0.0, 0.0), cell_px: int = 24) -> dict:
    """Overlay two plots: red removed, green added, grey both. Returns changed areas in mm."""
    import numpy as np  # noqa: PLC0415
    from PIL import Image  # noqa: PLC0415
    a = Image.open(old_png).convert("RGBA")
    b = Image.open(new_png).convert("RGBA")
    w, h = max(a.width, b.width), max(a.height, b.height)
    def ink(im):
        """Anything drawn, on a transparent or a white page alike."""
        px = np.asarray(im).astype(np.int16)
        alpha = px[..., 3] / 255.0
        darkest = 255 - (255 - px[..., :3].min(axis=2)) * alpha
        return np.pad(darkest < 215, ((0, h - im.height), (0, w - im.width)))

    ia, ib = ink(a), ink(b)
    img = np.full(ia.shape + (3,), 255, np.uint8)
    img[ia & ib] = (175, 175, 175)
    gone, new = ia & ~ib, ib & ~ia
    img[gone] = (214, 39, 40)
    img[new] = (0, 140, 60)
    Image.fromarray(img).save(out_png, optimize=True)
    # changed areas: coarse cells, joined when they touch
    diff = gone | new
    ch, cw = -(-diff.shape[0] // cell_px), -(-diff.shape[1] // cell_px)
    padded = np.pad(diff, ((0, ch * cell_px - diff.shape[0]), (0, cw * cell_px - diff.shape[1])))
    cells = padded.reshape(ch, cell_px, cw, cell_px).sum(axis=(1, 3)) > 3
    seen = np.zeros_like(cells)
    areas = []
    for cy, cx in zip(*np.nonzero(cells)):
        if seen[cy, cx]:
            continue
        stack, box = [(cy, cx)], [cx, cy, cx, cy]
        seen[cy, cx] = True
        while stack:
            y, x = stack.pop()
            box = [min(box[0], x), min(box[1], y), max(box[2], x), max(box[3], y)]
            for ny in range(max(0, y - 1), min(ch, y + 2)):
                for nx in range(max(0, x - 1), min(cw, x + 2)):
                    if cells[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        stack.append((ny, nx))
        to_mm = lambda c, off: round(float(c * cell_px * mm_per_px + off), 1)  # noqa: E731
        areas.append({"x_mm": [to_mm(int(box[0]), origin_mm[0]), to_mm(int(box[2]) + 1, origin_mm[0])],
                      "y_mm": [to_mm(int(box[1]), origin_mm[1]), to_mm(int(box[3]) + 1, origin_mm[1])]})
    areas.sort(key=lambda r: -(r["x_mm"][1] - r["x_mm"][0]) * (r["y_mm"][1] - r["y_mm"][0]))
    return {"image": str(out_png), "removed_px": int(gone.sum()), "added_px": int(new.sum()),
            "changed_areas": areas[:40], **({"more_areas": len(areas) - 40} if len(areas) > 40 else {})}


BOARD_VIEWS = {"top": ["F.Cu", "F.SilkS", "F.Fab", "Edge.Cuts"], "bottom": ["B.Cu", "B.SilkS", "B.Fab", "Edge.Cuts"]}


def board_visual(install, old: Path, new: Path, out: Path, crop: list[float], inner: int = 0) -> dict:
    views = dict(BOARD_VIEWS)
    for i in range(1, inner + 1):
        views[f"in{i}"] = [f"In{i}.Cu", "Edge.Cuts"]
    margin = 2.0
    w = crop[2] - crop[0] + 2 * margin
    ppm = max(4.0, min(40.0, 2400 / max(w, 1)))
    dpi = ppm * 25.4
    crop_mm = (crop[0] - margin, crop[1] - margin, crop[2] + margin, crop[3] + margin)
    results = {}
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
        t = Path(tmp)
        for view, layers in views.items():
            pngs = []
            for tag, board in (("old", old), ("new", new)):
                svg = t / f"{tag}_{view}.svg"
                r = fab.export_pcb(install, board, "svg", svg, layers=layers,
                                   options={"mode-single": True, "exclude-drawing-sheet": True})
                png = t / f"{tag}_{view}.png"
                if not r["ok"] or not _raster(svg, png, dpi, crop_mm):
                    return {"skipped": "kicad-cli or rsvg-convert could not plot the boards"}
                pngs.append(png)
            results[view] = overlay(pngs[0], pngs[1], out / f"board_{view}.png", 1 / ppm,
                                    origin_mm=crop_mm[:2])
    return results


def schematic_visual(install, old: Path, new: Path, out: Path) -> dict:
    results = {}
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-") as tmp:
        t = Path(tmp)
        dirs = {}
        for tag, sch in (("old", old), ("new", new)):
            d = t / tag
            d.mkdir()
            kcli.run_cli(install, ["sch", "export", "svg", "-o", str(d), str(sch)])
            stem = sch.stem
            dirs[tag] = {(p.stem[len(stem):].lstrip("-") or "root"): p for p in d.glob("*.svg")}
        if not dirs["old"] or not dirs["new"]:
            return {"skipped": "kicad-cli could not plot the schematics"}
        ppm = 6.0
        for page in sorted(set(dirs["old"]) | set(dirs["new"])):
            if page not in dirs["old"] or page not in dirs["new"]:
                results[page] = {"only_in": "new" if page in dirs["new"] else "old"}
                continue
            pa, pb = t / f"o_{page}.png", t / f"n_{page}.png"
            if not (_raster(dirs["old"][page], pa, ppm * 25.4) and _raster(dirs["new"][page], pb, ppm * 25.4)):
                return {"skipped": "rsvg-convert could not rasterise the plots"}
            name = page
            res = overlay(pa, pb, out / f"sch_{name}.png", 1 / ppm)
            if res["added_px"] or res["removed_px"]:
                results[name] = res
            else:
                Path(res["image"]).unlink()
                results[name] = {"unchanged": True}
    return results


# --- report ------------------------------------------------------------------

def diff_revisions(install, new: str | Path, old: str, output_dir: str | Path | None = None,
                   visual: bool = True) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="kicad-mcp-diff-"))
    try:
        o, n, label = _resolve(new, old, tmp)
        out = Path(output_dir) if output_dir else n.parent / "revision_diff"
        out.mkdir(parents=True, exist_ok=True)
        for stale in out.glob("*.png"):
            stale.unlink()
        report: dict = {"old": label, "new": str(n), "output_dir": str(out)}
        targets = []
        if n.suffix == ".kicad_pro":
            for suf in (".kicad_pcb", ".kicad_sch"):
                if n.with_suffix(suf).is_file() and o.with_suffix(suf).is_file():
                    targets.append((o.with_suffix(suf), n.with_suffix(suf)))
        else:
            targets.append((o, n))
        for a, b in targets:
            if b.suffix == ".kicad_pcb":
                fa, fb = _board_facts(a), _board_facts(b)
                report["board"] = diff_boards(fa, fb)
                if visual:
                    bb = [min(fa["bbox_mm"][0], fb["bbox_mm"][0]), min(fa["bbox_mm"][1], fb["bbox_mm"][1]),
                          max(fa["bbox_mm"][2], fb["bbox_mm"][2]), max(fa["bbox_mm"][3], fb["bbox_mm"][3])]
                    report["board_visual"] = board_visual(install, a, b, out, bb,
                                                          max(fa["copper_layers"], fb["copper_layers"]) - 2)
            elif b.suffix == ".kicad_sch":
                report["schematic"] = diff_schematics(_schematic_facts(install, a), _schematic_facts(install, b))
                if visual:
                    report["schematic_visual"] = schematic_visual(install, a, b, out)
            else:
                raise ToolInputError(f"Cannot diff {b.name}.",
                                     remedy="Pass a .kicad_pcb, .kicad_sch, .kicad_pro or project folder.")
        report["changed"] = any(report.get(k, {}).get("changed") for k in ("board", "schematic"))
        (out / "diff.json").write_text(json.dumps(report, indent=1), encoding="utf-8")
        (out / "diff.html").write_text(_html(report), encoding="utf-8")
        report["html"] = str(out / "diff.html")
        return report
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _html(r: dict) -> str:
    e = html.escape
    parts = [f"<h1>Revision diff</h1><p class=m>{e(r['old'])} → {e(r['new'])}</p>"]

    def table(title, rows, cols):
        if not rows:
            return ""
        head = "".join(f"<th>{e(c)}</th>" for c in cols)
        body = "".join("<tr>" + "".join(f"<td>{e(str(row.get(c, '')))}</td>" for c in cols) + "</tr>" for row in rows)
        return f"<h3>{e(title)} ({len(rows)})</h3><table><tr>{head}</tr>{body}</table>"

    for kind in ("schematic", "board"):
        d = r.get(kind)
        if not d:
            continue
        parts.append(f"<h2>{kind.title()}</h2>")
        if not d["changed"]:
            parts.append("<p>No structural change.</p>")
        for k, v in d.items():
            if k in ("changed", "totals") or not v:
                continue
            if isinstance(v[0], dict):
                parts.append(table(k.replace("_", " "), v, list(v[0].keys())))
            else:
                parts.append(f"<h3>{e(k.replace('_', ' '))} ({len(v)})</h3><p>{e(', '.join(v))}</p>")
        if "totals" in d:
            parts.append(table("totals", [{"what": k, "old": a, "new": b} for k, (a, b) in d["totals"].items()],
                               ["what", "old", "new"]))
        vis = r.get(f"{kind}_visual") or {}
        for view, res in vis.items():
            if isinstance(res, dict) and res.get("image"):
                img = Path(res["image"]).name
                parts.append(f"<h3>{e(view)}: <span class=r>removed</span> / <span class=g>added</span></h3>"
                             f"<img src='{e(img)}' alt='{e(view)}'>")
    style = ("body{font:14px system-ui,sans-serif;margin:24px;max-width:1400px;color:#1d1d1b}"
             "table{border-collapse:collapse;margin:6px 0 14px}td,th{border-bottom:1px solid #ddd;padding:3px 8px;"
             "text-align:left;font-size:13px}th{color:#666}img{max-width:100%;border:1px solid #ddd}"
             ".m{color:#666}.r{color:#d62728}.g{color:#008c3c}")
    return f"<!DOCTYPE html><html><head><meta charset=utf-8><title>Revision diff</title><style>{style}</style></head><body>{''.join(parts)}</body></html>"
