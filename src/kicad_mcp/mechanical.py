"""Interference of individually exported components in KiCad STEP coordinates."""
import itertools
import re
import tempfile
from pathlib import Path

from . import fab, pcb_file
from .errors import ToolInputError


def read(path, offset=(0, 0, 0)):
    try:
        from OCP.STEPControl import STEPControl_Reader
        from OCP.IFSelect import IFSelect_RetDone
        from OCP.gp import gp_Trsf, gp_Vec
        from OCP.BRepBuilderAPI import BRepBuilderAPI_Transform
        from OCP.BRepBndLib import BRepBndLib
        from OCP.Bnd import Bnd_Box
    except ImportError as exc:
        raise ToolInputError("Install the mechanical extra for STEP analysis.") from exc
    if Path(path).suffix.lower() not in {".stp", ".step"}:
        raise ToolInputError("Select a STEP file.")
    reader = STEPControl_Reader()
    if reader.ReadFile(str(path)) != IFSelect_RetDone or not reader.TransferRoots():
        raise ToolInputError("Could not load STEP geometry.")
    shape = reader.OneShape()
    move = gp_Trsf()
    move.SetTranslation(gp_Vec(*offset))
    shape = BRepBuilderAPI_Transform(shape, move, True).Shape()
    box = Bnd_Box()
    BRepBndLib.Add_s(shape, box)
    if box.IsVoid():
        raise ToolInputError("Empty STEP geometry.")
    return shape, box


def collisions(shapes):
    from OCP.BRepAlgoAPI import BRepAlgoAPI_Common
    from OCP.BRepGProp import BRepGProp
    from OCP.GProp import GProp_GProps
    hits = []
    for (a, (sa, ba)), (b, (sb, bb)) in itertools.combinations(shapes.items(), 2):
        if ba.IsOut(bb):
            continue
        op = BRepAlgoAPI_Common(sa, sb)
        if not op.IsDone():
            raise ToolInputError(f"Intersection failed for {a} and {b}.")
        props = GProp_GProps()
        BRepGProp.VolumeProperties_s(op.Shape(), props)
        if abs(props.Mass()) > 1e-6:
            hits.append(dict(first=a, second=b, volume_mm3=abs(props.Mass())))
    return hits


def check(install, board, refs, enclosure, offset):
    available = {fp["reference"] for fp in pcb_file.footprints(board)}
    shapes, missing = {}, []
    if enclosure:
        shapes["<enclosure>"] = read(enclosure, offset)
    with tempfile.TemporaryDirectory() as tmp:
        for i, ref in enumerate(sorted(available if refs is None else refs)):
            if ref not in available or not re.fullmatch(r"[\w.+-]+", ref):
                raise ToolInputError(f"Invalid component {ref}")
            target = Path(tmp)/f"{i}.step"
            res = fab.export_pcb(install, board, "step", target, options={
                "no-board-body": True, "component-filter": ref, "subst-models": True})
            if not res["ok"] or not target.exists():
                missing.append(ref)
            else:
                shapes[ref] = read(target)
        if enclosure:
            target = Path(tmp)/"board.step"
            res = fab.export_pcb(install, board, "step", target, options={"board-only": True})
            if not res["ok"]:
                raise ToolInputError("Could not export PCB body.")
            shapes["<board>"] = read(target)
    return dict(checked=list(shapes), missing=missing, complete=not missing and len(shapes)>1,
                collisions=collisions(shapes) if len(shapes)>1 else [])
