"""Run the server in KiCad's own Python when it was started in another one.

`pcbnew` loads only in the interpreter KiCad ships (on Linux, the system's), while
`uvx qbtapp-kicad-mcp` picks any Python. So on the first start an environment is
built from KiCad's interpreter, with this same version of the package, and the
server runs there, on the same stdin and stdout. Later starts reuse it.

Nothing here may write to stdout: over stdio it carries the MCP messages. When the
hand-off is not possible the server still starts, without the tools that need pcbnew.
KICAD_MCP_HANDOFF=0 turns it off.
"""

from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
from pathlib import Path

from .discovery import find_install, user_cache_root

PACKAGE = "qbtapp-kicad-mcp"
ENV_SWITCH = "KICAD_MCP_HANDOFF"
BUILD_TIMEOUT = 600
#: Optional extras, by a module each one brings.
EXTRAS = {"image": "rapidocr_onnxruntime", "mechanical": "OCP"}

#: Why this process stayed in a Python without pcbnew, for the tools' error.
failure: str | None = None


def _has(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def requirement() -> str | None:
    """What to install to get this same package, or None for a development checkout."""
    try:
        dist = importlib.metadata.distribution(PACKAGE)
    except importlib.metadata.PackageNotFoundError:
        return None
    extras = ",".join(name for name, module in EXTRAS.items() if _has(module))
    name = f"{PACKAGE}[{extras}]" if extras else PACKAGE
    source = json.loads(dist.read_text("direct_url.json") or "{}")
    if not source:
        return f"{name}=={dist.version}"
    if source.get("dir_info", {}).get("editable"):
        return None
    if vcs := source.get("vcs_info"):
        return f"{name} @ {vcs['vcs']}+{source['url']}@{vcs['commit_id']}"
    return f"{name} @ {source['url']}"


def _python_in(env_dir: Path) -> Path:
    return env_dir / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def _clean_env() -> dict[str, str]:
    """This environment without what would tie the other interpreter to this one."""
    drop = {"PYTHONHOME", "PYTHONPATH", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__"}
    return {k: v for k, v in os.environ.items() if k not in drop}


def _run(*command: str | Path) -> None:
    done = subprocess.run([str(c) for c in command], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env=_clean_env(), timeout=BUILD_TIMEOUT,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if done.returncode:
        output = done.stdout.decode("utf-8", "replace").strip()
        raise RuntimeError(f"{Path(command[0]).name} failed: {output[-600:] or done.returncode}")


def _build(target: Path, base_python: Path, wanted: str) -> None:
    """Make the environment beside `target` and rename it, so a half-built one is never used."""
    target.parent.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="new-", dir=target.parent))
    try:
        env_dir = work / "env"
        python = _python_in(env_dir)
        uv = os.environ.get("UV") or shutil.which("uv")  # uvx names itself in UV
        if uv:
            _run(uv, "venv", "--python", base_python, "--system-site-packages", env_dir)
            _run(uv, "pip", "install", "--python", python, wanted)
        else:
            _run(base_python, "-m", "venv", "--system-site-packages", env_dir)
            _run(python, "-m", "pip", "install", "--disable-pip-version-check", wanted)
        _run(python, "-c", "import importlib.util as u; "
                           "assert u.find_spec('pcbnew'), 'pcbnew is not in this Python'")
        try:
            env_dir.rename(target)
        except OSError:
            if not _python_in(target).is_file():  # else another client built it meanwhile
                raise
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _window_flags() -> int:
    """Share this process's console; without one, open none (a client may start us detached)."""
    import ctypes  # noqa: PLC0415
    return 0 if ctypes.windll.kernel32.GetConsoleCP() else subprocess.CREATE_NO_WINDOW


def kicad_environment() -> Path | None:
    """KiCad's Python with this package in it, built when missing; None if not applicable."""
    wanted = requirement()
    if wanted is None:
        return None
    base = find_install().python_path
    key = hashlib.sha256(f"{wanted}|{base}|{base.stat().st_mtime_ns}".encode()).hexdigest()[:12]
    target = user_cache_root() / "kicad-mcp" / "runtime" / key
    if not _python_in(target).is_file():
        print(f"kicad-mcp: first start, preparing KiCad's Python in {target}", file=sys.stderr, flush=True)
        _build(target, base, wanted)
    return _python_in(target)


def hand_off(argv: list[str]) -> int | None:
    """Run `argv` in KiCad's Python and return its exit code, or None to go on in this process."""
    global failure
    if os.environ.get(ENV_SWITCH) == "0" or _has("pcbnew") or {"-h", "--help"} & set(argv):
        return None
    try:
        python = kicad_environment()
    except Exception as exc:  # noqa: BLE001 - a limited server is better than none
        failure = str(exc)
        print(f"kicad-mcp: going on without pcbnew: {failure}", file=sys.stderr, flush=True)
        return None
    if python is None:
        return None
    command = [str(python), "-m", "kicad_mcp", *argv]
    env = {**_clean_env(), ENV_SWITCH: "0"}  # never twice
    if sys.platform != "win32":
        os.execve(command[0], command, env)
    signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl+C is for the server
    # The server takes over this process's own stdin, stdout and stderr, MCP messages included.
    return subprocess.call(command, env=env, stdin=0, stdout=1, stderr=2, creationflags=_window_flags())
