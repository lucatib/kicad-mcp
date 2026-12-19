"""Read the single-board CAM files produced by fab. Never extract archives."""
import json
import re
import tempfile
import zipfile
from pathlib import Path

from . import fab, pcb_file
from .errors import ToolInputError


def cam(name):
    return Path(name).suffix.lower() not in {".pdf", ".txt"} and (
        Path(name).suffix.lower().startswith(".g") or name.lower().endswith(".drl"))


def package(path, panel=False):
    if path.is_dir():
        return {p.name: p.read_bytes() for p in path.iterdir()
                if cam(p.name) and not p.is_symlink() and p.is_file()}
    files = {}
    with zipfile.ZipFile(path) as z:
        budget = 256 << 20
        for item in z.infolist():
            p = Path(item.filename)
            if not cam(p.name) or ("panel" in p.parts[:-1]) != panel:
                continue
            budget -= item.file_size
            if p.name in files or budget < 0:
                raise ToolInputError("Duplicate CAM filename or archive exceeds 256 MiB.")
            files[p.name] = z.read(item)
    return files


def normalized(name, data):
    if name.endswith(".gbrjob"):
        job = json.loads(data)
        job["Header"].pop("CreationDate", None)
        return job
    return [line for line in data.splitlines() if not line.startswith(
        (b"%TF.CreationDate,", b"G04 Created by KiCad ", b"; DRILL file KiCad ", b"; #@! TF.CreationDate,"))]


def profile_size(data):
    """Metric KiCad linear Edge.Cuts centerlines. Leave arcs to the full file comparison."""
    fmt = re.search(rb"%FSLAX\d(\d)Y\d(\d)\*%", data)
    if not fmt or b"%MOMM" not in data or re.search(rb"G0?[23]\*", data):
        return None
    points = re.findall(rb"X(-?\d+)Y(-?\d+)D0[12]\*", data)
    if len(points) < 3:
        return None
    axes = list(zip(*points))
    return [(max(map(int, coords))-min(map(int, coords))) / 10**int(fmt[i+1])
            for i, coords in enumerate(axes)]



def inspect(files, expected):
    missing = sorted(expected.keys() - files.keys())
    extra = sorted(files.keys() - expected.keys())
    changed, layers, drills = [], [], {}
    size = outline = None
    for name in sorted(files.keys() & expected.keys()):
        data = files[name]
        try:
            actual = normalized(name, data)
        except (ValueError, KeyError, TypeError, AttributeError):
            changed.append(name)
            continue
        if b"%TF.FileFunction,Profile," in data:
            outline = profile_size(data)
        reference = normalized(name, expected[name])
        if actual != reference:
            changed.append(name)
        if name.endswith(".gbrjob") and actual == reference:
            size = actual["GeneralSpecs"]["Size"]
        if name.endswith(".drl"):
            drills[name] = {"round": len(re.findall(rb"(?m)^X[+.\d-]+Y[+.\d-]+\r?$", data)),
                            "slots": data.count(b"G85") + data.count(b"M15")}
        m = re.search(rb"%TF.FileFunction,Copper,L(\d+),", data)
        if m:
            layers.append((int(m[1]), name))
    return {"ok": bool(layers and drills and size) and not (missing or extra or changed),
            "missing": missing, "unexpected": extra, "different": changed,
            "copper_order": sorted(layers), "drills": drills, "job_size_mm": size, "linear_outline_mm": outline}


def verify(install, board, path, variant, panel=False):
    src = pcb_file.require_board_file(board)
    files = package(Path(path).expanduser(), panel)
    with tempfile.TemporaryDirectory() as tmp:
        extra = ("User.Comments", "Cmts.User") if panel else ()
        fab.gerbers_and_drill(install, src, Path(tmp), variant, extra_layers=extra)
        return inspect(files, package(Path(tmp)))
