"""An alert on the screen of the PC the server runs on.

A tool result reaches only the model; what the person at KiCad has to do (reload
a board, look at a failed edit) is said to them directly. Nothing leaves the PC.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

def schematic_notice(paths):
    names = [p.name for p in sorted(paths) if p.suffix.lower() == ".kicad_sch"
             and p.with_name(f"~{p.name}.lck").is_file()]
    if not names:
        return {}
    message = (f"Changed on disk while open in KiCad: {', '.join(names)}. "
               "In the schematic editor use File > Revert to reload. "
               "Do not save first: saving overwrites the MCP changes. "
               "Reverting discards unsaved local edits in KiCad.")
    shown = show("KiCad MCP: reload the schematic", message)
    return {"kicad_reload": {"message": message, "alert_shown": shown}}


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


def _command(title: str, message: str) -> list[str] | None:
    if sys.platform == "win32":
        return [sys.executable, "-c", _MESSAGE_BOX, title, message]
    if sys.platform == "darwin":
        script = [part for line in _OSASCRIPT for part in ("-e", line)]
        return ["osascript", *script, title, message]
    tool = shutil.which("notify-send")
    return [tool, "-u", "critical", title, message] if tool else None


def show(title: str, message: str) -> bool:
    """Put the alert up without waiting for it to be closed. False when it could
    not be launched, or KICAD_MCP_NOTIFY=0 switched alerts off."""
    if os.environ.get("KICAD_MCP_NOTIFY") == "0":
        return False
    command = _command(title, message)
    if command is None:
        return False
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL, creationflags=flags)
    except OSError:
        return False
    return True
