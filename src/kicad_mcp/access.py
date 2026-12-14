"""What a client may reach: the script tool, and which folders the tools may touch.

Settings decided once when the server starts (see transport.parse):

- run_kicad_script runs arbitrary Python with the server's privileges. Over
  stdio the client is the person at the keyboard, so it stays on; over HTTP or
  SSE anyone holding a token reaches it, so it is off unless asked for with
  --allow-script (KICAD_MCP_ENABLE_SCRIPT=1). --no-script turns it off on stdio.
- --root (KICAD_MCP_ROOTS, separated by os.pathsep) limits every path a tool
  takes and the PCB it uses live to those folders and what is below them,
  symlinks resolved. With roots set the script tool is off by default too,
  since a script can open any file.
- --require-live-placement makes place_footprints require the requested PCB to
  be open in KiCad.
- A KiKit preset can run Python (plugin sections, post.script). A server that
  does not offer run_kicad_script panelises only with presets its operator
  named at start (--kikit-preset, KICAD_MCP_KIKIT_PRESETS): their content is
  read then, and a request's preset must match one of them.

Git revisions passed to diff_revisions as `old` are read from the repository
of `new`, which is checked.
"""
from __future__ import annotations

import inspect
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from .errors import KicadMcpError, ToolInputError

# Parameters that name a file or folder, in any tool.
PATH_PARAMS = frozenset({
    "path", "directory", "output", "output_dir", "board", "boards", "schematic",
    "project", "project_dir", "parent", "root", "source", "sources", "new", "old",
})


class PathOutsideRootsError(KicadMcpError):
    remedy = ("Use a file or folder inside the folders this server was started with "
              "(--root / KICAD_MCP_ROOTS), or ask whoever runs the server to add it.")


@dataclass
class Policy:
    script: bool = True
    roots: list[Path] = field(default_factory=list)
    require_live_placement: bool = False
    kikit_presets: list[dict] = field(default_factory=list)  # trusted, as read at start


POLICY = Policy()


def configure(transport: str, roots: list[str] | None = None, allow_script: bool | None = None,
              *, require_live_placement: bool = False, kikit_presets: list[str] | None = None) -> Policy:
    """Set the process-wide policy; `allow_script` None means the default for the transport."""
    resolved = []
    for r in roots or []:
        p = Path(r).expanduser().resolve()
        if not p.is_dir():
            raise SystemExit(f"kicad-mcp: --root {r!r} is not a folder")
        resolved.append(p)
    script = (transport == "stdio" and not resolved) if allow_script is None else allow_script
    POLICY.script, POLICY.roots = script, resolved
    POLICY.require_live_placement = require_live_placement
    trusted = []
    for f in kikit_presets or []:
        try:
            preset = json.loads(Path(f).expanduser().read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise SystemExit(f"kicad-mcp: --kikit-preset {f!r} is not a readable JSON preset: {exc}") from exc
        if not isinstance(preset, dict):
            raise SystemExit(f"kicad-mcp: --kikit-preset {f!r} is not a JSON object")
        trusted.append(preset)
    POLICY.kikit_presets = trusted
    return POLICY


def vet_kikit_preset(preset: Path | dict) -> Path | dict:
    """The preset KiKit may run: any one on a server that runs client code anyway,
    otherwise only an operator-trusted one (the copy read at start is returned)."""
    if POLICY.script:
        return preset
    remedy = ("KiKit presets can run Python, and this server does not run client- or project-supplied "
              "code. Ask whoever runs it to start it with --kikit-preset FILE (KICAD_MCP_KIKIT_PRESETS) "
              "for this preset, or pass panel=False.")
    if isinstance(preset, dict):
        content = preset
    else:
        try:
            content = json.loads(Path(preset).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            content = None
    for trusted in POLICY.kikit_presets:
        if content == trusted:
            return trusted
    raise ToolInputError("This KiKit preset is not one the server's operator trusts.", remedy=remedy)


def inside_roots(p: str | os.PathLike, base: Path | None = None) -> bool:
    if not POLICY.roots:
        return True
    q = Path(p).expanduser()
    if not q.is_absolute():
        q = (base or Path.cwd()) / q
    return _inside_resolved_roots(q.resolve())


def _inside_resolved_roots(path: Path) -> bool:
    return any(path.is_relative_to(root) for root in POLICY.roots)


def check_live_board(path: Path | None) -> None:
    """Apply the configured roots to the active PCB before live access."""
    if not POLICY.roots:
        return
    if path is None:
        raise ToolInputError("Cannot identify the open PCB as a saved board.",
                             remedy="Open a saved .kicad_pcb inside a configured root.")
    if not _inside_resolved_roots(path):
        raise PathOutsideRootsError("The open PCB is outside the folders this server may use.",
                                    remedy="Open a saved PCB inside a configured root.")


def _values(v) -> list:
    if isinstance(v, (str, os.PathLike)):
        return [v]
    if isinstance(v, (list, tuple)):
        return [x for x in v if isinstance(x, (str, os.PathLike))]
    return []


def check_call(fn, args: tuple, kwargs: dict) -> None:
    """Refuse a tool call whose path arguments leave the roots. No roots, no check."""
    if not POLICY.roots:
        return
    try:
        bound = inspect.signature(fn).bind_partial(*args, **kwargs)
    except TypeError:
        return  # the call itself is wrong; the tool reports that
    params = bound.arguments
    for name, value in params.items():
        if name not in PATH_PARAMS:
            continue
        for v in _values(value):
            if name == "old" and not Path(v).expanduser().exists():
                continue  # a git revision of `new`'s repository, which is checked
            if not inside_roots(v):
                raise PathOutsideRootsError(f"{name}={str(v)!r} is outside the folders this server may use.")
    # add_hierarchical_sheet: `file` is relative to the parent sheet's folder
    if "file" in params and "parent" in params and isinstance(params["file"], str):
        base = Path(params["parent"]).expanduser()
        base = (base if base.is_absolute() else Path.cwd() / base).parent
        if not inside_roots(params["file"], base):
            raise PathOutsideRootsError(f"file={params['file']!r} is outside the folders this server may use.")


def describe() -> dict:
    """For kicad_status: what this server lets clients do."""
    return {"run_kicad_script": "enabled" if POLICY.script else "disabled",
            "roots": [str(r) for r in POLICY.roots] or None,
            "require_live_placement": POLICY.require_live_placement,
            "kikit_presets": "any" if POLICY.script else len(POLICY.kikit_presets)}
