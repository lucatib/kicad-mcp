"""What the person at the PC has to know or do: said by the model, or in a dialog on the screen.

By default the server says it to the model, in a tool's result, for it to pass on.
With dialogs enabled (enable_dialogs, or KICAD_MCP_NOTIFY=1) it is also said on the
screen of the PC the server runs on. Nothing leaves the PC.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import sys
import threading
from collections import deque
from collections.abc import Iterator
from pathlib import Path

SCHEMATIC_TITLE = "KiCad MCP: reload the schematic"
#: Seconds without a schematic write that end a series of edits; its one alert goes up then.
SERIES_QUIET = 20.0


#: Said while no tool was running, waiting for the next result to carry it to the model.
_WAITING: deque[str] = deque(maxlen=10)


def _settings() -> Path:
    if env := os.environ.get("KICAD_MCP_SETTINGS"):
        return Path(env)
    return Path.home() / ".kicad-mcp" / "settings.json"


def _saved() -> dict:
    try:
        found = json.loads(_settings().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return found if isinstance(found, dict) else {}


def dialogs() -> bool:
    """Are dialogs enabled? KICAD_MCP_NOTIFY (0 or 1) wins over the saved choice; without either they are not."""
    env = os.environ.get("KICAD_MCP_NOTIFY")
    return env != "0" if env else _saved().get("dialogs") is True


def enable(enabled: bool) -> dict:
    """Save the choice for this and later sessions."""
    path = _settings()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**_saved(), "dialogs": bool(enabled)}, indent=2), encoding="utf-8")
    out = {"dialogs": dialogs(), "saved_in": str(path)}
    if dialogs() != bool(enabled):
        out["note"] = "KICAD_MCP_NOTIFY is set for this server and wins over the saved choice; unset it."
    elif enabled and not available():
        out["note"] = "This PC has nothing to show dialogs with: install zenity or kdialog."
    return out


def tell(title: str, message: str) -> None:
    """Say something that no running tool can: in a dialog, else through the model at the next result."""
    if not show(title, message):
        _WAITING.append(message)


def waiting() -> list[str]:
    """The messages for the model to pass on, once."""
    out = []
    while _WAITING:
        out.append(_WAITING.popleft())
    return out


def _open_schematics(paths) -> list[Path]:
    return [p for p in sorted(paths) if p.suffix.lower() == ".kicad_sch"
            and p.with_name(f"~{p.name}.lck").is_file()]


def _schematic_message(paths: list[Path]) -> str:
    return (f"Changed on disk while open in KiCad: {', '.join(p.name for p in paths)}. "
            "In the schematic editor use File > Revert to reload. "
            "Do not save first: saving overwrites the MCP changes. "
            "Reverting discards unsaved local edits in KiCad.")


class _Series:
    """One alert for a run of schematic edits, up once the run has paused.

    An edit of a file that an alert still on screen names adds none: the person
    has yet to reload it, and reloading brings in the later edits too.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: set[Path] = set()
        self._timer: threading.Timer | None = None
        self._up: list[tuple[subprocess.Popen, set[Path]]] = []

    def add(self, paths: list[Path]) -> bool:
        """Announce these edits with the series. False when no alert can be shown."""
        if SERIES_QUIET <= 0:
            return show(SCHEMATIC_TITLE, _schematic_message(paths))
        if not available():
            return False
        with self._lock:
            self._pending.update(paths)
            if self._timer is not None:
                self._timer.cancel()
            self._timer = threading.Timer(SERIES_QUIET, self.flush)
            self._timer.daemon = True
            self._timer.start()
        return True

    def flush(self) -> None:
        """Put up the alert for the edits so far, unless one on screen covers them."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            paths, self._pending = self._pending, set()
            self._up = [(alert, names) for alert, names in self._up if alert.poll() is None]
            told = set().union(*(names for _, names in self._up))
            fresh = _open_schematics(paths - told)  # a file closed meanwhile needs no reload
            if fresh:
                alert = _launch(SCHEMATIC_TITLE, _schematic_message(fresh))
                if alert is not None:
                    self._up.append((alert, set(fresh)))


_SERIES = _Series()
atexit.register(_SERIES.flush)  # a server stopped mid-series still says what it changed


def announce_schematics(paths) -> bool:
    """Have the series' alert name these schematics, those open in KiCad. False when none can be shown."""
    files = _open_schematics({Path(p).resolve() for p in paths})
    return bool(files) and _SERIES.add(files)


def schematic_notice(paths):
    files = _open_schematics(paths)
    if not files:
        return {}
    return {"kicad_reload": {"message": _schematic_message(files), "alert_shown": announce_schematics(files)}}


def reload_notice(path):
    board = Path(path).resolve()
    if board.suffix.lower() == ".kicad_sch":
        return schematic_notice([board])
    if board.suffix.lower() != ".kicad_pcb" or not board.with_name(f"~{board.name}.lck").is_file():
        return {}
    message = (f"{board.name} was changed on disk while KiCad has it open. "
               "In the PCB editor use File > Revert to reload it. "
               "Do not save first: saving overwrites the change. "
               "Reloading drops edits not saved in KiCad.")
    shown = show("KiCad MCP: reload the board", message)
    return {"kicad_reload": {"message": message, "alert_shown": shown}}


# Warning icon, brought to the front, above KiCad.
_MESSAGE_BOX = ("import ctypes, sys; "
                "ctypes.windll.user32.MessageBoxW(None, sys.argv[2], sys.argv[1], 0x30 | 0x10000 | 0x40000)")
_OSASCRIPT = ("on run argv", "display alert (item 1 of argv) message (item 2 of argv)", "end run")


def _commands(title: str, message: str) -> Iterator[list[str]]:
    if sys.platform == "win32":
        yield [sys.executable, "-c", _MESSAGE_BOX, title, message]
    elif sys.platform == "darwin":
        script = [part for line in _OSASCRIPT for part in ("-e", line)]
        yield ["osascript", *script, title, message]
    else:
        # Keep a process alive until dismissal so _Series can suppress repeats.
        if tool := shutil.which("zenity"):
            yield [tool, "--warning", "--no-markup", "--title", title, "--text", message]
        if tool := shutil.which("kdialog"):
            yield [tool, "--title", title, "--sorry", message]
        if tool := shutil.which("notify-send"):
            yield [tool, "-u", "critical", "-t", "0", title, message]


def available() -> bool:
    """Can an alert be shown: dialogs are enabled, and there is a way to."""
    return dialogs() and next(_commands("", ""), None) is not None


def show(title: str, message: str) -> bool:
    """Put the alert up without waiting for it to be closed. False when it could
    not be launched, or dialogs are not enabled."""
    return _launch(title, message) is not None


def show_picture(path: Path) -> bool:
    """Open a picture in the PC's own viewer. False when it could not be, or dialogs are not enabled."""
    if not dialogs():
        return False
    opener = {"win32": "explorer", "darwin": "open"}.get(sys.platform, "xdg-open")
    try:
        subprocess.Popen([opener, str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except OSError:
        return False
    return True


def _launch(title: str, message: str) -> subprocess.Popen | None:
    """Try installed helpers in order without waiting for dismissal."""
    if not dialogs():
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    for command in _commands(title, message):
        try:
            return subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL, creationflags=flags)
        except OSError:
            continue
    return None
