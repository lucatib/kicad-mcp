"""Content-addressed snapshots of individual saved designs."""
import difflib
import itertools
import hashlib
import os
import re
import tempfile
import threading
from pathlib import Path

from .errors import ToolInputError

_LOCK = threading.RLock()


def locations(path):
    p = Path(path).expanduser().absolute()
    if p.is_symlink() or p.suffix.lower() not in {".kicad_pcb", ".kicad_sch", ".kicad_pro", ".kicad_dru"}:
        raise ToolInputError("Choose a regular KiCad design, project or rules file.")
    folder = p.with_name("." + p.name + ".checkpoints")
    if folder.resolve() != p.parent.resolve() / folder.name:
        raise ToolInputError("Checkpoint directory must not redirect.")
    return p, folder


def digest(data):
    return hashlib.sha256(data).hexdigest()


def read(folder, key):
    if not re.fullmatch("[0-9a-f]{64}", key):
        raise ToolInputError("Expected the full checkpoint ID.")
    item = folder / key
    if item.is_symlink() or not item.is_file():
        raise ToolInputError("Checkpoint unavailable.")
    data = item.read_bytes()
    if digest(data) != key:
        raise ToolInputError("Damaged checkpoint.")
    return data


def replace(target, data):
    f = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
    temp = Path(f.name)
    try:
        with f:
            f.write(data)
        if target.is_file():
            temp.chmod(target.stat().st_mode)
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)


def save(path):
    with _LOCK:
        p, folder = locations(path)
        data = p.read_bytes()
        key = digest(data)
        folder.mkdir(exist_ok=True)
        if (folder / key).exists():
            read(folder, key)
        else:
            replace(folder / key, data)
        return {"checkpoint": key, "bytes": len(data)}


def listing(path):
    _, folder = locations(path)
    return {"checkpoints": sorted(
        [{"checkpoint": f.name, "modified": f.stat().st_mtime, "bytes": f.stat().st_size}
         for f in folder.glob("*") if re.fullmatch("[0-9a-f]{64}", f.name)
         and not f.is_symlink() and f.is_file()], key=lambda row: -row["modified"])}


def restore(path, checkpoint):
    with _LOCK:
        p, folder = locations(path)
        data = read(folder, checkpoint)
        previous = save(path)["checkpoint"] if p.exists() else None
        replace(p, data)
        return {"restored": checkpoint, "previous": previous, "instruction": "Reload the saved file in KiCad."}


def compare(path, first, second):
    p, folder = locations(path)
    a = read(folder, first)
    b = read(folder, second) if second else p.read_bytes()
    lines = difflib.unified_diff(a.decode().splitlines(True), b.decode().splitlines(True),
                                 first, second or p.name)
    patch = "".join(itertools.islice(lines, 501))
    return {"changed": a != b, "diff": patch[:32000], "truncated": len(patch) > 32000 or patch.count("\n") >= 501}
