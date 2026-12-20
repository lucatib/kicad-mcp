"""Evaluate disposable KiCad project copies before publishing any change."""
import json
import re
import shutil
import tempfile
from collections import Counter
from pathlib import Path

from . import analysis, board_edit, checkpoints, cli, copper, notify, pcb_file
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
    return {**notify.reload_notice(src), "checkpoint": key, "applied": True, "instruction": "Reload the saved file in KiCad."}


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


def drc_findings(drc):
    """The errors of a DRC run, each by its type and the items in it, and its open connections per net."""
    report = json.loads(Path(drc["report_file"]).read_text(encoding="utf-8"))
    errors = Counter((v["type"], tuple(sorted((i["description"], i["pos"]["x"], i["pos"]["y"]) for i in v["items"])))
                     for v in report["violations"] if v["severity"] == "error")
    opens = Counter()
    for row in report["unconnected_items"]:
        net = next((m[1] for m in (re.search(r"\[(.*)\]", i["description"]) for i in row["items"]) if m), "?")
        opens[net] += 1
    return errors, opens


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
    error_items, opens = drc_findings(drc)
    error_types = Counter()
    for (kind, _), n in error_items.items():
        error_types[kind] += n
    return dict(errors=drc["counts_by_severity"].get("error", 0),
                open_connections=drc["unconnected_count"], parity=drc["schematic_parity_count"],
                erc=len(issues), dfm=len(dfm["problems"])+dfm["drc_errors"],
                conflicts=len(placement["collisions"])+len(placement["outside_or_keepout"]),
                warnings=drc["counts_by_severity"].get("warning", 0), vias=vias, length_mm=round(length, 5),
                hpwl_mm=placement["hpwl_mm"], via_cost=round(unit_cost*vias, 5),
                types=drc["counts_by_type"], error_types=dict(error_types), open_nets=dict(opens),
                error_items={json.dumps(item): n for item, n in error_items.items()},
                schematic_checked=sch.exists())


#: What a trial may never have more of, whatever else it improves.
HARD = ("errors", "open_connections", "parity", "erc", "dfm", "conflicts")
#: DRC types that refilling zones and rerouting tracks cannot change.
NOT_COPPER = re.compile(r"silk|text|courtyard|footprint|^lib_|outline|padstack|unresolved|assertion|parity|net_conflict")


def rejection(new, old):
    """Why trial `new` is no improvement on `old`, or None when it is one.

    Nothing in HARD may grow, in total, per type of error or per open net. With
    that kept, fewer of any of them is worth extra warnings; otherwise the
    warnings may not grow either, and the copper has to get cheaper.
    """
    worse = [f"{k} {old[k]} -> {new[k]}" for k in HARD if new[k] > old[k]]
    worse += [f"new {k} error" for k in Counter(new["error_types"]) - Counter(old["error_types"])]
    worse += [f"connection opened on {k}" for k in Counter(new["open_nets"]) - Counter(old["open_nets"])]
    if Counter(new.get("error_items", {})) - Counter(old.get("error_items", {})):
        worse.append("new DRC error on different items")
    if worse:
        return "Worse: " + ", ".join(worse)
    if any(new[k] < old[k] for k in HARD):
        return None
    noise = Counter(new["types"]) - Counter(old["types"])
    if noise:
        return "No error or open connection less, and more warnings: " + ", ".join(sorted(noise))

    def cost(row):
        return row["length_mm"] + row["vias"]*5 + row["hpwl_mm"]*.1 + row["via_cost"]
    if new["warnings"] < old["warnings"] or cost(new) < cost(old):
        return None
    return "No cleaner, no shorter"


def mendable(row):
    """Whether refilling or rerouting could take anything off this board's DRC report."""
    return bool(row["open_connections"] or any(not NOT_COPPER.search(t) for t in row["types"]))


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
            if fix_only and not mendable(best):
                break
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
                reason = rejection(current, best)
                if fix_only and not reason and all(
                        current[k] >= best[k] for k in ("errors", "open_connections", "warnings")):
                    reason = "No DRC violation less"
                history.append(dict(iteration=i, accepted=not reason, metrics=current))
                if reason:
                    history[-1]["reason"] = reason
                else:
                    best, best_data = current, candidate.read_bytes()
            except Exception as exc:
                history.append(dict(iteration=i, accepted=False, failure=str(exc)))
    # Detailed item signatures are internal to acceptance and can be large.
    for metrics in [baseline, *(row["metrics"] for row in history if "metrics" in row)]:
        metrics.pop("error_items", None)
    result = dict(baseline=baseline, best=best, history=history, applied=False)
    if not history:
        result["reason"] = ("DRC has nothing to report." if not baseline["types"] else
                            "Refilling and rerouting cannot change these violations: "
                            + ", ".join(sorted(baseline["types"])))
    elif best is baseline:
        result["reason"] = "No trial was better than the board as it is. The history says why."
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
    notices = [notice["kicad_reload"] for dst in updates if (notice := notify.reload_notice(dst))]
    result = dict(previous=current, restored=restore, files=len(updates))
    if notices:
        result["kicad_reload"] = dict(message="\n".join(n["message"] for n in notices),
                                      alert_shown=all(n["alert_shown"] for n in notices))
    return result
