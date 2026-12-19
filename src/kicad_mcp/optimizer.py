"""Evaluate disposable KiCad project copies before publishing any change."""
import json
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from . import analysis, board_edit, checkpoints, cli, copper, pcb_file
from .editor import SchematicEditor
from .errors import ToolInputError

SUFFIXES = {".kicad_pro", ".kicad_dru", ".kicad_pcb", ".kicad_sch", ".kicad_sym",
            ".kicad_mod", ".kicad_wks", ".step", ".stp", ".wrl", ".kicad_jobset"}


def project_files(root):
    for p in root.rglob("*"):
        rel = p.relative_to(root)
        if any(s.startswith(".") or s.endswith("-backups") for s in rel.parts):
            continue
        if p.suffix.lower() not in SUFFIXES and p.name not in {"sym-lib-table", "fp-lib-table"}:
            continue
        if p.resolve() != root / rel or not p.is_file():
            raise ToolInputError(f"Unsupported project link: {rel}")
        yield p


def stage(src, directory):
    for p in list(project_files(src.parent)):
        if p.is_relative_to(directory) or p.suffix.lower() in {".step", ".stp", ".wrl"}:
            continue
        dst = directory / p.relative_to(src.parent)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(p, dst)
    dst = directory / src.name
    if not dst.is_file():
        raise ToolInputError("Expected a visible KiCad file.")
    return dst


def publish(src, initial, candidate):
    if src.read_bytes() != initial:
        raise ToolInputError("Source changed during evaluation. Retry after saving.")
    with pcb_file._LOCK, checkpoints._LOCK:
        key = checkpoints.save(src)["checkpoint"]
        if key != checkpoints.digest(initial):
            raise ToolInputError("Source changed during evaluation.")
        checkpoints.replace(src, candidate)
    return {"checkpoint": key, "applied": True, "instruction": "Reload the saved file in KiCad."}


def erc(install, schematic):
    report = cli.run_erc(install, schematic, fmt="json")
    if not report["report_file"]:
        raise ToolInputError("ERC failed to produce a report.")
    data = json.loads(Path(report["report_file"]).read_text(encoding="utf-8"))
    return [v for sheet in data["sheets"] for v in sheet["violations"]]


def repair(install, index, schematic, unused, apply):
    src = Path(schematic).resolve()
    if src.suffix != ".kicad_sch":
        raise ToolInputError("Expected a schematic.")
    initial = src.read_bytes()
    with tempfile.TemporaryDirectory() as tmp:
        path = stage(src, Path(tmp))
        before = erc(install, path)
        editor = SchematicEditor.load(path)
        marked = {}
        for ref, pins in unused.items():
            if not pins:
                raise ToolInputError("Specify exact intentionally unused pin numbers.")
            marked[ref] = editor.mark_pins_unused(index, ref, pin_numbers=pins)
        if marked:
            editor.save()
        after = erc(install, path) if marked else before

        def signatures(rows):
            return Counter((v["severity"], v["type"], v["description"]) for v in rows)

        improved = signatures(after) < signatures(before)
        result = dict(before=len(before), after=len(after), remaining=after[:50],
                      marked=marked, improved=improved, applied=False)
        if improved and apply:
            result.update(publish(src, initial, path.read_bytes()))
        return result


def score(install, board, fab, unit_cost):
    from . import layout_review as lr
    sch = board.with_suffix(".kicad_sch")
    drc = cli.pcb_drc(install, board, schematic_parity=sch.exists(), refill_zones=True)
    if not drc.get("report_file") or drc.get("schematic_parity_count") is None:
        raise ToolInputError("DRC or schematic parity unavailable.")
    dfm = analysis.check_dfm(install, board, fab)
    issues = erc(install, sch) if sch.exists() else []
    with pcb_file._LOCK:
        api = pcb_file._pcbnew()
        pcb = pcb_file.load(board)
        tracks = list(pcb.GetTracks())
        vias = sum(isinstance(t, api.PCB_VIA) for t in tracks)
        length = sum(t.GetLength()/1e6 for t in tracks if not isinstance(t, api.PCB_VIA))
    placement = lr.metrics(*lr.layout(board), [], 0)
    return dict(errors=drc["counts_by_severity"].get("error", 0),
                open_connections=drc["unconnected_count"], parity=drc["schematic_parity_count"],
                erc=len(issues), dfm=len(dfm["problems"])+dfm["drc_errors"],
                conflicts=len(placement["collisions"])+len(placement["outside_or_keepout"]),
                warnings=drc["counts_by_severity"].get("warning", 0), vias=vias, length_mm=round(length, 5),
                hpwl_mm=placement["hpwl_mm"], via_cost=round(unit_cost*vias, 5),
                types=drc["counts_by_type"], schematic_checked=sch.exists())


HARD = ("errors", "open_connections", "parity", "erc", "dfm", "conflicts", "warnings")


def better(new, old):
    if any(new[k] > old[k] for k in HARD) or Counter(new["types"]) - Counter(old["types"]):
        return False

    def rank(row):
        return [row[k] for k in HARD] + [row["length_mm"] + row["vias"]*5 +
                                        row["hpwl_mm"]*.1 + row["via_cost"]]
    return rank(new) < rank(old)


def optimize(install, board, iterations, place, nets, apply, fab, unit_cost, fix_only=False):
    from . import layout_review as lr
    if not 1 <= iterations <= 12 or not 0 <= unit_cost < float("inf"):
        raise ToolInputError("Use 1 through 12 iterations and nonnegative via cost.")
    src = pcb_file.require_board_file(board).resolve()
    initial = best_data = src.read_bytes()
    history = []
    with tempfile.TemporaryDirectory() as tmp:
        work = stage(src, Path(tmp)/"source")
        baseline = best = score(install, work, fab, unit_cost)
        for i in range(iterations):
            trial = Path(tmp)/f"trial{i}"
            shutil.copytree(work.parent, trial)
            candidate = trial / src.name
            candidate.write_bytes(best_data)
            try:
                if i == 0:
                    copper.fill_zones(candidate)
                else:
                    if place and i % 2 and not any(t.IsLocked() for t in pcb_file.load(candidate).GetTracks()):
                        plan = lr.propose(*lr.layout(candidate), [], max(.5, 2/i), .3)
                        if plan["complete"] and plan["placements"]:
                            board_edit.place_footprints(candidate, plan["placements"])
                    board_edit.route(candidate, nets=nets, grid=(.635, .5, .4, .25)[(i-1)%4],
                                     via_cost=8+i*2, allow_partial=True)
                current = score(install, candidate, fab, unit_cost)
                accept = better(current, best)
                if fix_only:
                    accept &= any(current[k] < best[k] for k in ("errors", "open_connections", "warnings"))
                if accept:
                    best, best_data = current, candidate.read_bytes()
                history.append(dict(iteration=i, accepted=accept, metrics=current))
            except Exception as exc:
                history.append(dict(iteration=i, accepted=False, failure=str(exc)))
    result = dict(baseline=baseline, best=best, history=history, applied=False)
    if apply and best_data != initial:
        result.update(publish(src, initial, best_data))
    return result

def snapshot(project, restore=None, listing=False):
    """Deduplicate project assets. Only restore design files below this root."""
    root = Path(project).resolve()
    if not root.is_dir() or root == Path(root.anchor):
        raise ToolInputError("Select a project directory.")
    store = root / ".kicad-snapshots"
    if store.resolve() != store:
        raise ToolInputError("Snapshot location redirects.")
    if listing:
        return {"checkpoints": sorted(p.stem for p in store.glob("*.json"))}
    store.mkdir(exist_ok=True)
    manifest = {}
    for p in project_files(root):
        data = p.read_bytes()
        key = checkpoints.digest(data)
        if not (store/key).exists():
            checkpoints.replace(store/key, data)
        else:
            checkpoints.read(store, key)
        manifest[p.relative_to(root).as_posix()] = key
    if not manifest and restore is None:
        raise ToolInputError("No project files found.")
    data = json.dumps(manifest, sort_keys=True).encode()
    current = checkpoints.digest(data)
    target = store / (current+".json")
    if target.is_symlink():
        raise ToolInputError("Snapshot manifest redirects.")
    checkpoints.replace(target, data)
    if restore is None:
        return dict(checkpoint=current, files=len(manifest))
    if restore not in snapshot(project, listing=True)["checkpoints"]:
        raise ToolInputError("Unknown snapshot ID.")
    target = store / (restore+".json")
    if target.is_symlink():
        raise ToolInputError("Manifest redirects.")
    data = target.read_bytes()
    if checkpoints.digest(data) != restore:
        raise ToolInputError("Damaged manifest.")
    updates = {}
    for name, key in json.loads(data).items():
        dst = root/name
        if (dst.resolve() != dst or not dst.is_relative_to(root) or ":" in name or
                any(t.startswith(".") for t in Path(name).parts) or
                (dst.suffix.lower() not in SUFFIXES and dst.name not in {"sym-lib-table", "fp-lib-table"})):
            raise ToolInputError("Invalid snapshot path.")
        updates[dst] = checkpoints.read(store, key)
    for dst, data in updates.items():
        dst.parent.mkdir(parents=True, exist_ok=True)
        checkpoints.replace(dst, data)
    return dict(previous=current, restored=restore, files=len(updates))
