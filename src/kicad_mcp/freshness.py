"""Is the code this server runs still the code on disk?

The package is installed editable, so a `git pull` or rebase rewrites src/
under a running server. Python keeps the modules it imported at start, so the
server goes on running the old code: fixes that are plainly in the repo do not
apply, and the errors they fixed come back (on 2026-11-28 a server started two
minutes before a rebase kept Remove() in unroute_board and poisoned pcbnew).

A snapshot of the package's .py files is taken when this module is imported,
which server.py does first; `report()` compares it with the files now.
"""

from __future__ import annotations

import time
from datetime import datetime, timezone
from pathlib import Path

PACKAGE = Path(__file__).resolve().parent
RESTART_REMEDY = ("Restart the KiCad MCP server (Reconnect it in /mcp, or restart the client) "
                  "so it loads the code now on disk.")
_LIST_LIMIT = 20


def snapshot(package: Path = PACKAGE) -> dict[str, int]:
    """Modification time of every .py file in the package, by path relative to it."""
    out: dict[str, int] = {}
    for path in package.rglob("*.py"):
        try:
            out[path.relative_to(package).as_posix()] = path.stat().st_mtime_ns
        except OSError:  # removed while listing
            continue
    return out


LOADED = snapshot()
STARTED = time.time()


def changes(loaded: dict[str, int] | None = None, package: Path = PACKAGE) -> dict[str, list[str]]:
    """Files changed, added or removed since `loaded` (by default the snapshot at start)."""
    before = LOADED if loaded is None else loaded
    now = snapshot(package)
    return {
        "changed": sorted(p for p in before.keys() & now.keys() if before[p] != now[p]),
        "added": sorted(now.keys() - before.keys()),
        "removed": sorted(before.keys() - now.keys()),
    }


def report(loaded: dict[str, int] | None = None, package: Path = PACKAGE) -> dict | None:
    """None while the code on disk is the code that was loaded; otherwise what changed."""
    diff = changes(loaded, package)
    files = diff["changed"] + diff["added"] + diff["removed"]
    if not files:
        return None
    out: dict = {
        "message": (f"{len(files)} source file(s) of this server changed on disk after it started; "
                    "it is still running the old code, so recent fixes do not apply yet."),
        "remedy": RESTART_REMEDY,
    }
    for key, names in diff.items():
        if names:
            out[key] = names[:_LIST_LIMIT]
    return out


def status() -> dict:
    """For kicad_status: when the server started and whether its code is current."""
    started = datetime.fromtimestamp(STARTED, tz=timezone.utc).astimezone().isoformat(timespec="seconds")
    stale = report()
    out: dict = {"started": started, "code": "stale" if stale else "current"}
    if stale:
        out["stale"] = stale
    return out
