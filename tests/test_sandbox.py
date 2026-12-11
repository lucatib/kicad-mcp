"""run_kicad_script when the live connection is gone, and its commit helper.

A script that touches `board` while KiCad is unreachable used to die with
"'NoneType' object has no attribute ..." -- true, but it hides the reason the
board is None. The connection error has to reach the caller.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_mcp import sandbox, session
from kicad_mcp.errors import NotConnectedError


@pytest.fixture
def offline(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise NotConnectedError("Could not reach KiCad: Timed out")

    monkeypatch.setattr(sandbox.SESSION, "connect", refuse)


def test_a_script_failing_on_a_missing_board_says_why_the_board_is_missing(offline):
    out = sandbox._execute_script("board.get_shapes()")

    assert out["ok"] is False
    assert "Timed out" in out["live_connection"]["message"]
    assert out["live_connection"]["remedy"]


def test_the_connection_error_is_visible_to_the_script(offline):
    out = sandbox._execute_script("result = connection_error")

    assert "Timed out" in out["result"]


def test_a_script_that_succeeds_offline_carries_no_connection_noise(offline):
    out = sandbox._execute_script("result = 1 + 1")

    assert out["ok"] is True
    assert "live_connection" not in out


class FakeBoard:
    def __init__(self):
        self.log = []

    def begin_commit(self):
        self.log.append("begin")
        return "c1"

    def push_commit(self, commit, message=""):
        self.log.append(("push", commit, message))

    def drop_commit(self, commit):
        self.log.append(("drop", commit))


@pytest.fixture
def live(monkeypatch):
    board = FakeBoard()
    monkeypatch.setattr(sandbox.SESSION, "connect", lambda **kwargs: SimpleNamespace(get_board=lambda: board))
    return board


def test_board_commit_pushes_one_undo_step(live):
    out = sandbox._execute_script("with board_commit('Move J1'):\n    pass")

    assert out["ok"] is True
    assert live.log == ["begin", ("push", "c1", "Move J1")]


def test_a_board_lookup_can_recover_after_a_quick_connection_failure(monkeypatch):
    board = FakeBoard()
    attempts = []

    def connect(force):
        attempts.append(force)
        if not force:
            raise NotConnectedError("Could not reach KiCad: Connection refused")
        return SimpleNamespace(get_board=lambda: board)

    monkeypatch.setattr(sandbox.SESSION, "connect", connect)

    out = sandbox._execute_script("with board_commit('Recovered'):\n    pass")

    assert out["ok"] is True
    assert board.log == ["begin", ("push", "c1", "Recovered")]
    assert attempts == [False, True]


@pytest.mark.parametrize("stall_at_board_lookup", [False, True])
def test_startup_skips_a_second_connection_after_an_ipc_timeout(monkeypatch, stall_at_board_lookup):
    attempts = []

    def stall():
        raise ConnectionError("Error receiving reply from KiCad: Timed out")

    def connect(force):
        attempts.append(force)
        if not stall_at_board_lookup:
            stall()
        return SimpleNamespace(get_board=stall)

    monkeypatch.setattr(sandbox.SESSION, "connect", connect)
    out = sandbox._execute_script("result = (kicad is not None, board is None)")
    assert out["ok"] is True and out["result"] == repr((stall_at_board_lookup, True))
    assert attempts == [False]


def test_a_failed_reconnect_clears_the_old_script_client(monkeypatch):
    def board_unavailable():
        raise ConnectionError("KiCad closed the connection")

    def connect(force):
        if force:
            raise NotConnectedError("Could not reach KiCad: Connection refused")
        return SimpleNamespace(get_board=board_unavailable)

    monkeypatch.setattr(sandbox.SESSION, "connect", connect)
    out = sandbox._execute_script("result = (kicad, board, connection_error)")

    assert out["ok"] is True
    assert out["result"] == "(None, None, 'Could not reach KiCad: Connection refused')"


def test_board_commit_drops_the_commit_when_the_script_raises(live):
    out = sandbox._execute_script("with board_commit('x'):\n    raise ValueError('bad')")

    assert out["ok"] is False
    assert live.log == ["begin", ("drop", "c1")]


def test_board_commit_without_a_board_names_the_connection_error(offline):
    out = sandbox._execute_script("with board_commit('x'):\n    pass")

    assert "NotConnectedError" in out["traceback"]
    assert "Timed out" in out["traceback"]


class FakeKiCad:
    made = 0

    def __init__(self):
        FakeKiCad.made += 1
        self.alive = True

    def get_version(self):
        if not self.alive:
            raise ConnectionError("Error receiving reply from KiCad: Timed out")
        return "10.0.6"


def test_a_dead_cached_client_is_replaced_not_returned(monkeypatch):
    import kipy

    monkeypatch.setattr(kipy, "KiCad", FakeKiCad)
    s = session.Session()
    first = s.connect()
    first.alive = False

    second = s.connect()

    assert second is not first
    assert second.alive


def test_worker_session_preserves_client_name_on_reconnect(monkeypatch):
    import kipy

    clients = []

    def connect(client_name):
        clients.append(client_name)
        return FakeKiCad()

    monkeypatch.setattr(kipy, "KiCad", connect)
    worker = session.Session(client_name="worker")
    worker.connect()
    worker.connect(force=True)
    assert clients == ["worker", "worker"]


@pytest.fixture
def worker_offline(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_API_SOCKET", f"ipc://{tmp_path / 'no-editor.sock'}")


def test_script_worker_returns_captured_output_and_result(worker_offline):
    result = sandbox.run_script("print('worker output'); result = 1 + 1")
    assert result == {"ok": True, "stdout": "worker output\n", "result": "2"}


def test_timed_out_worker_is_stopped_and_the_next_script_can_run(worker_offline):
    result = sandbox.run_script(
        "import os, time\nprint('🔥' * 60000, end=f':{os.getpid()}')\ntime.sleep(60)", timeout=6,
    )

    assert not result["ok"]
    assert result["timed_out"]
    assert "Stopped the script worker" in result["message"]
    output, worker_pid = result["stdout"].rsplit(":", 1)
    assert len(result["stdout"]) == 8000
    assert output == "🔥" * len(output)
    if os.name == "posix":
        with pytest.raises(ProcessLookupError):
            os.kill(int(worker_pid), 0)
    assert sandbox.run_script("result = 2") == {"ok": True, "stdout": "", "result": "2"}


def test_script_output_compacts_its_bounded_tail(tmp_path):
    path = tmp_path / "stdout"
    with sandbox._ScriptOutput(path) as output:
        for _ in range(5):
            output.write("🔥" * 10000)
            assert path.stat().st_size <= 128000
        output.write("tail")

    assert sandbox._output_tail(path, 16000) == "🔥" * 15996 + "tail"


def test_script_output_can_retry_after_a_failed_compaction(tmp_path, monkeypatch):
    path = tmp_path / "stdout"
    replace = Path.replace

    def refused(*args):
        raise PermissionError("The output file is temporarily in use.")

    with sandbox._ScriptOutput(path) as output:
        output.write("🔥" * 16000)
        output.write("🔥" * 16000)
        monkeypatch.setattr(Path, "replace", refused)
        with pytest.raises(PermissionError):
            output.write("lost")
        assert sandbox._output_tail(path, 16000) == "🔥" * 16000
        monkeypatch.setattr(Path, "replace", replace)
        output.write("kept")

    assert sandbox._output_tail(path, 16000) == "🔥" * 15996 + "kept"


def test_timeout_during_output_compaction_keeps_completed_writes(worker_offline):
    code = """\
import time
from pathlib import Path

replace = Path.replace
def pause_before_publish(self, target):
    if self.name == "stdout.next":
        time.sleep(60)
    return replace(self, target)

Path.replace = pause_before_publish
print("🔥" * 16000, end="")
print("🔥" * 15999, end=".")
print("next", end="")
"""
    result = sandbox.run_script(code, timeout=6)
    assert result["timed_out"]
    assert result["stdout"] == "🔥" * 7999 + "."


def test_successful_worker_returns_the_capped_unicode_tail(worker_offline):
    result = sandbox.run_script("print('🔥' * 60000, end='tail')")
    assert result["ok"]
    assert result["stdout"] == "🔥" * 15996 + "tail"


def test_worker_reports_exit_without_a_result(worker_offline):
    result = sandbox.run_script("import os\nprint('leaving')\nos._exit(2)")
    assert result["ok"] is False
    assert result["error"] == "ScriptWorkerExited"
    assert "exit code 2" in result["message"]
    assert result["remedy"] and result["stdout"] == "leaving\n"


def test_long_worker_diagnostics_keep_the_fault_heading(monkeypatch):
    heading = "Fatal Python error: Segmentation fault\n"
    trace = heading + "Python frame\n" + "C stack frame\n" * 1000

    def run(args, **kwargs):
        (Path(args[-2]) / "stderr").write_text(trace, encoding="utf-8")
        return subprocess.CompletedProcess(args, -11)

    monkeypatch.setattr(sandbox.subprocess, "run", run)
    result = sandbox.run_script("pass")
    assert result["error"] == "ScriptWorkerExited"
    assert result["stderr"] == trace[:4000]


@pytest.mark.skipif(os.name != "posix", reason="uses the POSIX core dump limit")
def test_worker_native_abort_returns_output_and_a_fault_trace(worker_offline):
    result = sandbox.run_script(
        "import os, resource\n"
        "resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
        "print('before abort')\n"
        "os.abort()"
    )
    assert result["ok"] is False
    assert result["error"] == "ScriptWorkerExited"
    assert result["stdout"] == "before abort\n"
    assert "Fatal Python error: Aborted" in result["stderr"]


def test_worker_bootstrap_preserves_the_servers_import_root(tmp_path, monkeypatch, worker_offline):
    imports = tmp_path / "imports"
    imports.mkdir()
    (imports / "helper.py").write_text("value = 42", encoding="utf-8")
    (tmp_path / "json.py").write_text("# A file in the working directory", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(imports))

    result = sandbox.run_script("from helper import value\nresult = value")
    assert result == {"ok": True, "stdout": "", "result": "42"}


def test_worker_reports_a_bootstrap_failure(monkeypatch):
    def run(args, **kwargs):
        return subprocess.CompletedProcess(args, 1)

    monkeypatch.setattr(sandbox.subprocess, "run", run)
    result = sandbox.run_script("pass")
    assert result["error"] == "ScriptWorkerExited"
    assert "failed to start" in result["message"]
    assert "Python environment" in result["remedy"]
    assert result["stdout"] == result["stderr"] == ""


def test_python_exit_returns_a_traceback(worker_offline):
    result = sandbox.run_script("import sys\nsys.exit(0)")
    assert result["ok"] is False
    assert "SystemExit: 0" in result["traceback"]


def _call_script_tool(timeout=30):
    from kicad_mcp.server import mcp

    response = asyncio.run(mcp.call_tool("run_kicad_script", {"code": "pass", "timeout": timeout}))
    assert not response.is_error
    return json.loads(response.content[0].text)


def test_tool_reports_a_missing_interpreter_as_a_start_failure(tmp_path, monkeypatch):
    missing = tmp_path / "missing-python.exe"
    monkeypatch.setattr(sandbox, "_worker_python", lambda: (str(missing), None))

    result = _call_script_tool()

    assert result["ok"] is False
    assert result["error"] == "ScriptWorkerExited"
    assert "failed to start" in result["message"]
    assert "Python environment" in result["remedy"]


@pytest.mark.parametrize("timeout", [0, -1])
def test_tool_returns_immediate_timeout_without_starting_a_worker(monkeypatch, timeout):
    def unexpected(*args, **kwargs):
        pytest.fail("The worker started with an expired deadline.")

    monkeypatch.setattr(sandbox, "_run_worker", unexpected)
    result = _call_script_tool(timeout)
    assert result["ok"] is False
    assert result["timed_out"] is True
    assert result["timeout_seconds"] == timeout
    assert result["stdout"] == ""
    assert result["message"] and result["remedy"]


def test_worker_has_its_own_deadline(tmp_path, worker_offline):
    (tmp_path / "script.py").write_text("import time; time.sleep(30)", encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-m", "kicad_mcp.sandbox", "test-worker", str(tmp_path), "1"],
        stdin=subprocess.DEVNULL, capture_output=True, timeout=15,
    )

    assert result.returncode != 0
    assert b"Timeout" in (tmp_path / "stderr").read_bytes()
    assert not (tmp_path / "result.json").exists()


def test_script_stays_busy_until_worker_exit_and_commit_cleanup(monkeypatch):
    running = threading.Event()
    stop = threading.Event()
    cleaning = threading.Event()
    finish = threading.Event()

    def run(args, **kwargs):
        running.set()
        assert stop.wait(5)
        raise subprocess.TimeoutExpired(args, kwargs["timeout"])

    def cleanup(client_name, document):
        cleaning.set()
        assert finish.wait(5)

    monkeypatch.setattr(sandbox.subprocess, "run", run)
    monkeypatch.setattr(sandbox, "_drop_interrupted_commit", cleanup)

    def assert_busy():
        response = _call_script_tool()
        assert response["ok"] is False
        assert response["error"] == "ScriptBusy"
        assert response["message"] and response["remedy"]

    with ThreadPoolExecutor(max_workers=1) as executor:
        result = executor.submit(sandbox.run_script, "pass", timeout=1)
        try:
            assert running.wait(5)
            assert_busy()
            stop.set()
            assert cleaning.wait(5)
            assert_busy()
        finally:
            stop.set()
            finish.set()
        assert result.result(timeout=5)["timed_out"]

    assert sandbox.run_script("pass", timeout=1)["timed_out"]


def test_worker_uses_real_interpreter_in_windows_venv(monkeypatch):
    interpreter = r"C:\Python312\python.exe"
    launcher = r"C:\project\.venv\Scripts\python.exe"
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    monkeypatch.setattr(sandbox.sys, "executable", launcher)
    monkeypatch.setattr(sandbox.sys, "_base_executable", interpreter)

    executable, environment = sandbox._worker_python()

    assert executable == interpreter
    assert environment["__PYVENV_LAUNCHER__"] == launcher


def test_windows_worker_uses_current_executable_if_there_is_no_base(monkeypatch):
    monkeypatch.setattr(sandbox.sys, "platform", "win32")
    monkeypatch.setattr(sandbox.sys, "_base_executable", None)
    assert sandbox._worker_python() == (sys.executable, None)


@pytest.mark.parametrize("cleanup_error", [None, "KiCad is unavailable"])
def test_normal_worker_exit_still_discards_an_open_commit(monkeypatch, cleanup_error):
    cleaned = []

    def run(args, **kwargs):
        folder = Path(args[-2])
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0)
        assert (folder / "script.py").read_text(encoding="utf-8") == "pass"
        (folder / "result.json").write_text('{"ok": true}', encoding="utf-8")
        (folder / "document.pb").touch()
        return subprocess.CompletedProcess(args, 0)

    def cleanup(client_name, document):
        assert document.is_file()
        cleaned.append(client_name)
        return cleanup_error

    monkeypatch.setattr(sandbox.subprocess, "run", run)
    monkeypatch.setattr(sandbox, "_drop_interrupted_commit", cleanup)

    result = sandbox.run_script("pass")
    assert result["ok"] and result["stdout"] == ""
    assert result.get("cleanup_error") == cleanup_error
    assert len(cleaned) == 1


@pytest.mark.parametrize("state, attempts", [
    ("open", 1), ("busy_then_open", 2), ("busy", 3), ("another_board", 1), ("closed", 1),
    ("no_editor", 1), ("does not has a commit in progress", 1),
    ("does not have a commit in progress", 1), ("other_error", 1),
])
def test_cleanup_checks_the_document_and_drops_the_workers_commit(tmp_path, monkeypatch, state, attempts):
    import kipy
    from kipy.errors import ApiError
    from kipy.proto.common import ApiStatusCode
    from kipy.proto.common.commands.editor_commands_pb2 import CommitAction
    from kipy.proto.common.types.base_types_pb2 import DocumentSpecifier, DocumentType

    from test_live_commit_document import _end_commit_header

    recorded = DocumentSpecifier(type=DocumentType.DOCTYPE_PCB, board_filename="recorded.kicad_pcb")
    document = tmp_path / "document.pb"
    document.write_bytes(recorded.SerializeToString())
    queries, sent = [], []

    def documents(doc_type):
        assert doc_type == DocumentType.DOCTYPE_PCB
        queries.append(doc_type)
        if state == "busy" or (state == "busy_then_open" and len(queries) == 1):
            raise ApiError("KiCad is busy", code=ApiStatusCode.AS_BUSY)
        if state == "closed":
            return []
        if state == "no_editor":
            raise ApiError("no handler available for GetOpenDocuments")
        if state == "another_board":
            return [DocumentSpecifier(type=doc_type, board_filename="other.kicad_pcb")]
        return [recorded]

    def send(command, response_type):
        sent.append(command)
        if state == "other_error" or state.startswith("does not"):
            raise ApiError(state)
        return response_type()

    def connect(client_name, timeout_ms):
        assert client_name == "worker"
        assert timeout_ms == 500
        return SimpleNamespace(_client=SimpleNamespace(send=send), get_open_documents=documents)

    monkeypatch.setattr(kipy, "KiCad", connect)
    monkeypatch.setattr(sandbox.time, "sleep", lambda seconds: None)
    error = sandbox._drop_interrupted_commit("worker", document)
    assert len(queries) == attempts
    if state in {"busy", "another_board", "other_error"}:
        assert error and "worker" in error
    else:
        assert error is None
    if state in {"closed", "no_editor", "busy", "another_board"}:
        assert not sent
    else:
        (command,) = sent
        assert command.action == CommitAction.CMA_DROP
        assert _end_commit_header(command).document == recorded
