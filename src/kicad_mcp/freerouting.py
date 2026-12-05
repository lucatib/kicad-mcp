"""Freerouting, the external autorouter `route_board` can hand a board to.

The board goes out as a Specctra DSN (pcbnew's own export), Freerouting's CLI
routes it, and the session file it writes comes back through pcbnew's SES
import. This module only finds, installs and runs Freerouting; `board_edit`
does the export and import.

Which Freerouting runs, first found wins:
1. KICAD_MCP_FREEROUTING: a freerouting-cli executable or a freerouting .jar
   (a jar needs Java 21+, from JAVA_HOME or PATH);
2. the newest version `install_latest` unpacked under `install_root()`;
3. `freerouting-cli` or `freerouting` on PATH.

`install_latest` takes the CLI build for this platform from the project's
GitHub releases (it carries its own Java runtime) and checks it against the
release's SHA-256 list before unpacking.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .errors import ToolInputError

REPO = "freerouting/freerouting"
_API = f"https://api.github.com/repos/{REPO}/releases/latest"
_LATEST_TTL = 3600.0
_latest_cache: tuple[float, dict] | None = None

_INSTALL_REMEDY = ("Call install_freerouting to download the latest release, or set "
                   "KICAD_MCP_FREEROUTING to a freerouting-cli executable or freerouting .jar.")


@dataclass(frozen=True)
class Install:
    command: tuple[str, ...]
    path: str
    version: str | None
    source: str  # "env", "managed" or "path"

    def to_dict(self) -> dict:
        return {"path": self.path, "version": self.version, "source": self.source}


def install_root() -> Path:
    """Where `install_latest` unpacks releases, one folder per version."""
    if env := os.environ.get("KICAD_MCP_FREEROUTING_HOME"):
        return Path(env)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "kicad-mcp" / "freerouting"


def _version_key(v: str) -> tuple:
    return tuple(int(p) if p.isdigit() else 0 for p in re.split(r"[.\-]", v))


def _cli_in(folder: Path) -> Path | None:
    names = ("freerouting-cli.exe", "freerouting-cli") if sys.platform == "win32" else ("freerouting-cli",)
    for name in names:
        found = sorted(folder.rglob(name))
        if found:
            return found[0]
    return None


def _java() -> str | None:
    if home := os.environ.get("JAVA_HOME"):
        exe = Path(home) / "bin" / ("java.exe" if sys.platform == "win32" else "java")
        if exe.is_file():
            return str(exe)
    return shutil.which("java")


def _command_for(path: Path) -> tuple[str, ...]:
    if path.suffix.lower() == ".jar":
        java = _java()
        if java is None:
            raise ToolInputError(f"{path.name} is a jar and no Java was found to run it.",
                                 remedy="Set JAVA_HOME to a Java 21+ install, or call install_freerouting "
                                        "for the CLI build, which brings its own Java.")
        return (java, "-jar", str(path))
    return (str(path),)


def _version_from_name(path: Path) -> str | None:
    m = re.search(r"(\d+\.\d+\.\d+)", str(path))
    return m.group(1) if m else None


def find() -> Install | None:
    """The Freerouting that would run, or None."""
    if env := os.environ.get("KICAD_MCP_FREEROUTING"):
        p = Path(env)
        if not p.is_file():
            raise ToolInputError(f"KICAD_MCP_FREEROUTING points to {env}, which is not a file.",
                                 remedy=_INSTALL_REMEDY)
        return Install(_command_for(p), str(p), _version_from_name(p), "env")
    root = install_root()
    if root.is_dir():
        for folder in sorted((d for d in root.iterdir() if d.is_dir()),
                             key=lambda d: _version_key(d.name), reverse=True):
            if cli := _cli_in(folder):
                return Install((str(cli),), str(cli), folder.name, "managed")
    for name in ("freerouting-cli", "freerouting"):
        if exe := shutil.which(name):
            p = Path(exe)
            return Install((exe,), exe, _version_from_name(p.resolve()), "path")
    return None


def require() -> Install:
    inst = find()
    if inst is None:
        raise ToolInputError("Freerouting is not installed.", remedy=_INSTALL_REMEDY)
    return inst


def _get(url: str, timeout: float) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "kicad-mcp",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 - fixed https URLs
        return r.read()


def latest(timeout: float = 5.0, refresh: bool = False) -> dict:
    """The latest release on GitHub: {"version", "published", "assets": {name: url}}. Cached for an hour."""
    global _latest_cache
    if not refresh and _latest_cache and time.monotonic() - _latest_cache[0] < _LATEST_TTL:
        return _latest_cache[1]
    data = json.loads(_get(_API, timeout))
    out = {
        "version": str(data["tag_name"]).lstrip("v"),
        "published": data.get("published_at"),
        "assets": {a["name"]: a["browser_download_url"] for a in data.get("assets", [])},
    }
    _latest_cache = (time.monotonic(), out)
    return out


def status() -> dict:
    """Installed and latest version, for kicad_status. Never raises."""
    out: dict = {}
    try:
        inst = find()
    except ToolInputError as exc:
        inst = None
        out["error"] = exc.as_dict()
    out["installed"] = inst.to_dict() if inst else None
    try:
        rel = latest()
        out["latest"] = rel["version"]
    except Exception as exc:  # noqa: BLE001 - offline is fine
        out["latest"] = None
        out["latest_error"] = f"could not ask GitHub: {exc}"
    v = inst.version if inst else None
    if v and out["latest"]:
        out["up_to_date"] = _version_key(v) >= _version_key(out["latest"])
    if inst is None or out.get("up_to_date") is False:
        out["remedy"] = "Call install_freerouting to install the latest release."
    return out


def _platform_asset(version: str) -> str:
    machine = platform.machine().lower()
    arch = "arm64" if machine in ("arm64", "aarch64") else "x64"
    if sys.platform == "win32":
        return f"freerouting-cli-{version}-windows-x64.zip"
    if sys.platform == "darwin":
        return f"freerouting-cli-{version}-macos-{arch}.tar.gz"
    return f"freerouting-cli-{version}-linux-{arch}.tar.gz"


def _checksums(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-fA-F]{64}", parts[0]):
            out[parts[-1].lstrip("*")] = parts[0].lower()
    return out


def _safe_extract(archive: Path, dest: Path) -> None:
    dest = dest.resolve()
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as z:
            for name in z.namelist():
                if not (dest / name).resolve().is_relative_to(dest):
                    raise ToolInputError(f"The archive holds a path outside its folder: {name}")
            z.extractall(dest)
    else:
        with tarfile.open(archive) as t:
            t.extractall(dest, filter="data")


def install_latest(force: bool = False, timeout: float = 300.0) -> dict:
    """Download and unpack the latest Freerouting CLI for this platform, checked against its SHA-256."""
    rel = latest(refresh=True)
    version = rel["version"]
    target = install_root() / version
    if not force and target.is_dir() and _cli_in(target):
        cli = _cli_in(target)
        return {"version": version, "path": str(cli), "installed": False,
                "note": "This version is already installed."}
    asset = _platform_asset(version)
    if asset not in rel["assets"]:
        raise ToolInputError(f"Release {version} has no {asset}.",
                             remedy=f"Download Freerouting from https://github.com/{REPO}/releases "
                                    "and set KICAD_MCP_FREEROUTING to it.")
    sums_name = next((n for n in rel["assets"] if n.endswith("checksums.txt")), None)
    if sums_name is None:
        raise ToolInputError(f"Release {version} publishes no checksums, so its download cannot be checked.")
    expected = _checksums(_get(rel["assets"][sums_name], 30).decode()).get(asset)
    if expected is None:
        raise ToolInputError(f"{sums_name} lists no checksum for {asset}.")
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-freerouting-") as tmp:
        archive = Path(tmp) / asset
        archive.write_bytes(_get(rel["assets"][asset], timeout))
        got = hashlib.sha256(archive.read_bytes()).hexdigest()
        if got != expected:
            raise ToolInputError(f"{asset} does not match its published SHA-256 ({got} != {expected}).",
                                 remedy="Try again; if it persists, the download is not the published file.")
        staging = Path(tmp) / "unpacked"
        _safe_extract(archive, staging)
        if _cli_in(staging) is None:
            raise ToolInputError(f"{asset} holds no freerouting-cli executable.")
        if target.exists():
            shutil.rmtree(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staging), str(target))
    cli = _cli_in(target)
    if sys.platform != "win32":
        cli.chmod(cli.stat().st_mode | 0o111)
    return {"version": version, "path": str(cli), "installed": True, "sha256": expected,
            "source": rel["assets"][asset]}


_SUMMARY = re.compile(r"Auto-routing stage completed.*?\((\d+) unrouted and (\d+) violations\)")


def run(dsn: Path, ses: Path, passes: int, threads: int, optimize: bool, timeout: float) -> dict:
    """Route `dsn` into `ses`. Returns {"version", "unrouted", "violations", "seconds", "log_tail"}."""
    inst = require()
    args = [*inst.command, "-de", str(dsn), "-do", str(ses),
            f"--router.autorouter.max_passes={passes}",
            f"--router.max_threads={threads}",
            "--usage_and_diagnostic_data.disable_analytics=true",
            "-l", "en"]
    if not optimize:
        args.append("--router.optimizer.enabled=false")
    if inst.path.lower().endswith(".jar"):
        args.append("--gui.enabled=false")
    start = time.monotonic()
    try:
        proc = subprocess.run(args, cwd=dsn.parent, stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        raise ToolInputError(
            f"Freerouting did not finish in {timeout:.0f} s, and it writes its result only at the end.",
            remedy="Raise `timeout`, lower `passes`, or pass optimize=False.") from exc
    log = (proc.stdout or "") + (proc.stderr or "")
    tail = log.strip().splitlines()[-15:]
    if proc.returncode != 0 or not ses.is_file():
        said = f": {' | '.join(tail[-5:])}" if tail else ""
        raise ToolInputError(
            f"Freerouting failed (exit code {proc.returncode}) and wrote no session file{said}",
            remedy="Check the board exports to DSN in KiCad (File > Export > Specctra DSN).")
    m = None
    for m in _SUMMARY.finditer(log):
        pass
    return {
        "version": inst.version,
        "unrouted": int(m.group(1)) if m else None,
        "violations": int(m.group(2)) if m else None,
        "seconds": round(time.monotonic() - start, 1),
        "log_tail": tail,
    }
