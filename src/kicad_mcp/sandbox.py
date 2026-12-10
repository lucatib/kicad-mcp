"""The escape hatch: run Python against the KiCad API in-process.

This exists so the server has complete API coverage from day one. Curated tools
cover the common paths; anything else is a script. It also means new curated
tools can be justified by observed use rather than guessed at.

Security posture, stated plainly: this is arbitrary local code execution with the
user's privileges. That is the deliberate trade for full API access, not an
oversight. Run the server only against KiCad instances and files you trust.
"""

from __future__ import annotations

import contextlib
import gc
import io
import threading
import traceback
from typing import Any

from .errors import NotConnectedError
from .session import SESSION

_SCRIPT_CAPTURE_LOCK = threading.Lock()


def _build_globals() -> dict[str, Any]:
    """Pre-import what scripts almost always need.

    `board` is fetched leniently: a script that only wants pcbnew or file parsing
    should not fail merely because the PCB editor happens to be closed.
    """
    from . import cli, generator, schematic, sexpr, symbols, units

    env: dict[str, Any] = {
        "__name__": "__kicad_mcp_script__",
        "sexpr": sexpr,
        "units": units,
        "schematic": schematic,
        "symbols": symbols,
        "generator": generator,
        "cli": cli,
    }

    try:
        import kipy

        env["kipy"] = kipy
    except Exception:  # noqa: BLE001 - optional
        env["kipy"] = None

    try:
        import pcbnew

        from .pcb_file import guard_pcbnew

        env["pcbnew"] = guard_pcbnew(pcbnew)
    except Exception:  # noqa: BLE001 - optional
        env["pcbnew"] = None

    # Why `kicad` or `board` is None is kept, not swallowed: a script that then
    # fails on "'NoneType' object has no attribute" needs the real reason.
    error: Exception | None = None
    try:
        env["kicad"] = SESSION.connect()
    except Exception as exc:  # noqa: BLE001 - script may not need a live connection
        env["kicad"] = None
        error = exc

    try:
        env["board"] = SESSION.board()
    except Exception as exc:  # noqa: BLE001
        env["board"] = None
        error = error or exc

    env["__connection_error__"] = error
    env["connection_error"] = None if error is None else str(error)
    env["board_commit"] = _board_commit(env["board"], error)
    return env


def _board_commit(board, error: Exception | None):
    """`with board_commit("message"):` -- every change inside is one undo step.

    The commit is dropped if the block raises, so a failing script cannot leave
    a commit open in KiCad.
    """

    @contextlib.contextmanager
    def board_commit(message: str = ""):
        if board is None:
            raise NotConnectedError(
                f"No board to commit to: {error or 'the PCB editor is not open'}"
            )
        from .pcb_live import begin_commit, end_commit
        commit = begin_commit(board)
        try:
            yield commit
        except BaseException:
            end_commit(board, commit, drop=True)
            raise
        end_commit(board, commit, message)

    return board_commit


def _connection_report(exc: Exception) -> dict:
    out = {"error": type(exc).__name__, "message": str(exc)}
    remedy = getattr(exc, "remedy", "")
    if remedy:
        out["remedy"] = remedy
    return out


def run_script(code: str, timeout: int = 30) -> dict:
    """Execute `code`, returning captured output and any `result` value.

    Runs on a worker thread so a runaway script cannot wedge the server. Python
    cannot forcibly kill a thread, so on timeout we report and let it finish in
    the background rather than pretending it was stopped.
    """
    env = _build_globals()
    stdout = io.StringIO()
    outcome: dict[str, Any] = {}

    def target() -> None:
        if not _SCRIPT_CAPTURE_LOCK.acquire(blocking=False):
            outcome.update(ok=False, error="ScriptBusy",
                           message="Another script is still running. Retry when it finishes.",
                           remedy="If an earlier script timed out, it may never finish: restart the "
                                  "MCP server (reconnect it in the client) to run scripts again.")
            return
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stdout):
                exec(code, env)  # noqa: S102 - arbitrary execution is the point
            outcome["ok"] = True
        except Exception:  # noqa: BLE001 - tracebacks are the useful output here
            outcome["ok"] = False
            outcome["traceback"] = traceback.format_exc()
        finally:
            _SCRIPT_CAPTURE_LOCK.release()

    worker = threading.Thread(target=target, daemon=True)
    worker.start()
    worker.join(timeout)

    if worker.is_alive():
        return {
            "ok": False,
            "timed_out": True,
            "timeout_seconds": timeout,
            "stdout": stdout.getvalue()[-8000:],
            "message": (
                f"Script exceeded {timeout}s and is still running in the background; "
                "Python cannot forcibly terminate it."
            ),
            "remedy": ("Raise the timeout, or make the script incremental. Until this script "
                       "ends, other scripts are refused; if it never ends, restart the MCP server."),
        }

    if "error" in outcome:
        return outcome

    result: dict[str, Any] = {
        "ok": outcome.get("ok", False),
        "stdout": stdout.getvalue()[-16000:],
    }
    if "traceback" in outcome:
        result["traceback"] = outcome["traceback"][-4000:]
        if env["__connection_error__"] is not None:
            result["live_connection"] = _connection_report(env["__connection_error__"])
    if "result" in env:
        try:
            result["result"] = repr(env["result"])[:8000]
        except Exception as exc:  # noqa: BLE001 - repr can fail on odd objects
            result["result"] = f"<unreprable: {exc}>"
    warning = _pcbnew_health(env)
    if warning:
        result["pcbnew_broken"] = warning
    return result


def _pcbnew_health(env: dict[str, Any]) -> dict | None:
    """Drop the script's names now, so any item it took off a board with Remove()
    is collected here rather than poisoning a later, unrelated tool call, then
    probe pcbnew. Once broken it stays broken for this process."""
    from . import pcb_file

    pcbnew = env.get("pcbnew")
    env.clear()
    gc.collect()
    if pcbnew is None or not pcb_file.pcbnew_poisoned(pcbnew):
        return None
    pcb_file._CACHE.clear()
    return {"message": "This script left pcbnew in this server process broken: board tools will "
                       "fail with SwigPyObject errors until the server restarts. Cause: "
                       "board.Remove(item) on an item that was then garbage-collected.",
            "remedy": pcb_file.POISONED_REMEDY}
