"""The escape hatch: run trusted Python against the KiCad API in a worker process.

This exists so the server has complete API coverage from day one. Curated tools
cover the common paths; anything else is a script. It also means new curated
tools can be justified by observed use rather than guessed at.

A worker can be stopped at the deadline even when a native pcbnew call
hangs with the worker's GIL held. The server stays available for later calls.

Security posture, stated plainly: this is arbitrary local code execution with the
user's privileges. That is the deliberate trade for full API access, not an
oversight. Run the server only against KiCad instances and files you trust.
"""

from __future__ import annotations

import contextlib
import faulthandler
import gc
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from typing import Any
from uuid import uuid4

from .errors import NoEditorOpenError, NotConnectedError
from .session import SESSION, Session, translate

_SCRIPT_LOCK = threading.Lock()

# Keep the server's first import root. "python -m" would prepend the current
# directory even when the server was started through its console entry point.
_WORKER_BOOTSTRAP = """\
import sys
first = sys.argv.pop(1)
if sys.path[:1] == [""]:
    sys.path.pop(0)
if first:
    sys.path.insert(0, first)
import runpy
runpy.run_module("kicad_mcp.sandbox", run_name="__main__", alter_sys=True)
"""


def _build_globals(session: Session = SESSION) -> dict[str, Any]:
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

    board = error = None
    for force in (False, True):
        client = None
        try:
            client = session.connect(force=force)
            # This connection just passed its version check. Session.board()
            # would ping it again before asking for the PCB.
            board = client.get_board()
            error = None
            break
        except Exception as exc:  # noqa: BLE001 - scripts may work without KiCad
            error = exc if isinstance(exc, (NoEditorOpenError, NotConnectedError)) else translate(exc)
            # Retry quick failures such as a connection refused at startup.
            # A stalled peer has already used a full IPC timeout.
            if isinstance(error, NoEditorOpenError) or (
                isinstance(error, NotConnectedError)
                and any(marker in str(error).lower() for marker in ("timed out", "timeout"))
            ):
                break

    # Keep the real connection error available to scripts working offline.
    env["kicad"] = client
    env["board"] = board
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
    """Start one worker, enforce its deadline, and finish cleanup before the next call."""
    if not _SCRIPT_LOCK.acquire(blocking=False):
        return {
            "ok": False,
            "error": "ScriptBusy",
            "message": "Another script is still running or being cleaned up.",
            "remedy": "Retry when the other script call returns.",
        }
    try:
        if timeout <= 0:
            return _timeout_result(timeout, "The script deadline expired before the worker started.")
        return _run_worker(code, timeout)
    finally:
        # Hold the lock until the cleanup attempt has finished.
        _SCRIPT_LOCK.release()


def _timeout_result(timeout: int, message: str) -> dict:
    return {
        "ok": False,
        "timed_out": True,
        "timeout_seconds": timeout,
        "stdout": "",
        "message": message,
        "remedy": "Raise the timeout or split the script into smaller steps.",
    }


def _worker_python() -> tuple[str, dict[str, str] | None]:
    base = getattr(sys, "_base_executable", None)
    if sys.platform == "win32" and base and os.path.normcase(sys.executable) != os.path.normcase(base):
        # CPython's venv launcher assigns the interpreter to a job after
        # starting it. Spawn the interpreter directly, as multiprocessing
        # does, so we can wait for that exact process on timeout.
        return base, {**os.environ, "__PYVENV_LAUNCHER__": sys.executable}
    return sys.executable, None


_OUTPUT_CHARS = 16000
_OUTPUT_BYTES = 4 * _OUTPUT_CHARS


class _ScriptOutput(io.TextIOBase):
    """Keep a bounded tail and publish each compaction atomically."""

    encoding = "utf-8"
    errors = "backslashreplace"

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.Lock()
        self._file = None
        self._file = path.open("w+b", buffering=0)

    def writable(self) -> bool:
        return True

    def write(self, text: str) -> int:
        data = text[-_OUTPUT_CHARS:].encode(self.encoding, self.errors)[-_OUTPUT_BYTES:]
        with self._lock:
            if self.closed:
                raise ValueError("I/O operation on closed script output")
            if self._file is None:
                self._file = self._path.open("a+b", buffering=0)
            position = self._file.tell()
            if position + len(data) > 2 * _OUTPUT_BYTES:
                # Compact back to one tail, leaving room for further writes.
                # The old file stays readable until the new tail is complete.
                keep = _OUTPUT_BYTES - len(data)
                self._file.seek(position - keep)
                next_tail = self._path.with_suffix(".next")
                next_tail.write_bytes(self._file.read(keep) + data)
                self._file.close()
                # Reopen on the next write, even if this replacement fails.
                self._file = None
                next_tail.replace(self._path)
            else:
                self._file.write(data)
        return len(text)

    def close(self) -> None:
        if self._file is not None:
            self._file.close()
        super().close()


def _output_tail(path: Path, limit: int) -> str:
    if not path.is_file():
        return ""
    with path.open("rb") as output:
        # UTF-8 uses at most four bytes per character.
        end = output.seek(0, os.SEEK_END)
        output.seek(max(0, end - 4 * limit))
        return output.read(4 * limit).decode("utf-8", errors="replace")[-limit:]


def _worker_start_failure(detail: str) -> dict:
    return {
        "ok": False,
        "error": "ScriptWorkerExited",
        "message": f"The script worker failed to start ({detail}).",
        "remedy": "Check the server's Python environment and KiCad MCP installation.",
        "stderr": "",
    }


def _run_worker(code: str, timeout: int) -> dict:
    # KiCad associates commits with the client name. The server can reconnect
    # with the worker's name to drop its commit after the process exits.
    client_name = f"kicad-mcp-script-{uuid4().hex}"
    executable, env = _worker_python()
    import_root = os.path.abspath(sys.path[0]) if sys.path else ""
    with tempfile.TemporaryDirectory(prefix="kicad-mcp-script-", ignore_cleanup_errors=True) as tmp:
        folder = Path(tmp)
        # File-backed input and output keep the timeout independent of pipe
        # writes at startup or a program inheriting an output pipe.
        (folder / "script.py").write_text(code, encoding="utf-8")
        result_file = folder / "result.json"
        document = folder / "document.pb"
        diagnostics = folder / "stderr"
        try:
            proc = subprocess.run(
                [executable, "-c", _WORKER_BOOTSTRAP, import_root, client_name, str(folder), str(timeout)],
                env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=timeout, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except subprocess.TimeoutExpired:
            result = _timeout_result(timeout, f"Stopped the script worker after {timeout}s.")
        except OSError as exc:
            result = _worker_start_failure(str(exc))
        else:
            if proc.returncode == 0 and result_file.is_file():
                result = json.loads(result_file.read_text(encoding="utf-8"))
            elif diagnostics.is_file():
                # Keep the fault heading and Python frames before a long C trace.
                with diagnostics.open("rb") as trace:
                    stderr = trace.read(4 * 4000).decode("utf-8", errors="replace")[:4000]
                result = {
                    "ok": False,
                    "error": "ScriptWorkerExited",
                    "message": f"The script worker exited without a result (exit code {proc.returncode}).",
                    "remedy": "Check the captured output and worker traceback before retrying.",
                    "stderr": stderr,
                }
            else:
                result = _worker_start_failure(f"exit code {proc.returncode}")
        finally:
            # A script can leave a commit open even when it returns normally.
            cleanup_error = _drop_interrupted_commit(client_name, document)
        if cleanup_error:
            result["cleanup_error"] = cleanup_error
        limit = 8000 if result.get("timed_out") else _OUTPUT_CHARS
        result["stdout"] = _output_tail(folder / "stdout", limit)
        return result


def _drop_interrupted_commit(client_name: str, document: Path) -> str | None:
    if not document.is_file():
        return None

    try:
        from kipy import KiCad
        from kipy.board import Board, Commit
        from kipy.errors import ApiError
        from kipy.proto.common import ApiStatusCode
        from kipy.proto.common.types.base_types_pb2 import DocumentType, KIID

        from .pcb_live import end_commit

        recorded = document.read_bytes()
        kicad = KiCad(client_name=client_name, timeout_ms=500)
        for attempt in range(3):
            try:
                docs = kicad.get_open_documents(DocumentType.DOCTYPE_PCB)
                if not docs:
                    return None  # The PCB editor closed while the worker was running.
                if docs[0].SerializeToString() != recorded:
                    return f"The worker's PCB is no longer active. Check KiCad for client {client_name}."
                # KiCad accepts Drop without an ID for this document and API client.
                end_commit(Board(kicad._client, docs[0]), Commit(KIID()), drop=True)
                return None
            except ApiError as exc:
                if exc.code != ApiStatusCode.AS_BUSY or attempt == 2:
                    raise
                time.sleep(0.15)
    except Exception as exc:  # noqa: BLE001 - cleanup failures must not hide the worker result
        if isinstance(translate(exc), NoEditorOpenError):
            return None
        if not any(message in str(exc).lower() for message in ("does not has a commit in progress",
                                                               "does not have a commit in progress")):
            return f"Could not confirm KiCad commit cleanup for client {client_name}: {exc}"
    return None


def _execute_script(code: str, env: dict[str, Any] | None = None) -> dict:
    """Execute in the calling process using the worker's prepared globals."""
    if env is None:
        env = _build_globals()
    result: dict[str, Any] = {}
    try:
        exec(code, env)  # noqa: S102 - arbitrary execution is the point
        result["ok"] = True
    except BaseException:  # the result should survive even a script calling sys.exit()
        result["ok"] = False
        result["traceback"] = traceback.format_exc()[-4000:]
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
    """Collect the script's board items before checking whether SWIG was damaged."""
    from . import pcb_file

    pcbnew = env.get("pcbnew")
    env.clear()
    gc.collect()
    if pcbnew is None or not pcb_file.pcbnew_poisoned(pcbnew):
        return None
    return {"message": "This script damaged pcbnew inside its worker process.",
            "remedy": "Use board.Delete(item) rather than board.Remove(item), then retry."}


def _worker_main(name: str, folder: Path) -> None:
    code = (folder / "script.py").read_text(encoding="utf-8")
    env = _build_globals(Session(client_name=name))
    if env["board"] is not None:
        marker = folder / "document.tmp"
        marker.write_bytes(env["board"]._doc.SerializeToString())
        marker.replace(folder / "document.pb")
    with _ScriptOutput(folder / "stdout") as stdout:
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stdout):
            response = _execute_script(code, env)
    (folder / "result.json").write_text(json.dumps(response), encoding="utf-8")


if __name__ == "__main__":
    name, directory, timeout = sys.argv[1:]
    folder = Path(directory)
    # This file receives only the worker's own failure traceback and fault
    # handler output. Native tools can write arbitrarily to process stderr.
    with (folder / "stderr").open("wb", buffering=0) as diagnostics:
        faulthandler.enable(file=diagnostics, all_threads=False)
        # The parent normally enforces the deadline. The watchdog covers an orphan.
        faulthandler.dump_traceback_later(float(timeout) + 1, file=diagnostics, exit=True)
        try:
            _worker_main(name, folder)
        except BaseException:
            diagnostics.write(traceback.format_exc()[-4000:].encode("utf-8", "backslashreplace"))
            os._exit(1)
        finally:
            faulthandler.cancel_dump_traceback_later()
    # Native wx threads can keep Python alive after plotting.
    os._exit(0)
