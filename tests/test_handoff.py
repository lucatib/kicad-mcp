"""Started in a Python without pcbnew, the server moves to KiCad's own."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from kicad_mcp import handoff


@pytest.fixture(autouse=True)
def _elsewhere(monkeypatch):
    monkeypatch.delenv(handoff.ENV_SWITCH, raising=False)
    monkeypatch.setattr(handoff, "failure", None)
    monkeypatch.setattr(handoff, "_has", lambda module: False)


def _dist(monkeypatch, direct_url=None):
    text = json.dumps(direct_url) if direct_url else None
    monkeypatch.setattr(handoff.importlib.metadata, "distribution",
                        lambda name: SimpleNamespace(version="1.2.3", read_text=lambda f: text))


@pytest.mark.parametrize("direct_url, wanted", [
    (None, "qbtapp-kicad-mcp==1.2.3"),
    ({"url": "file:///x/p.whl", "archive_info": {}}, "qbtapp-kicad-mcp @ file:///x/p.whl"),
    ({"url": "https://h/r.git", "vcs_info": {"vcs": "git", "commit_id": "abc"}},
     "qbtapp-kicad-mcp @ git+https://h/r.git@abc"),
    ({"url": "file:///x", "dir_info": {"editable": True}}, None),
])
def test_requirement_is_this_same_package(monkeypatch, direct_url, wanted):
    _dist(monkeypatch, direct_url)
    assert handoff.requirement() == wanted


def test_requirement_keeps_the_extras(monkeypatch):
    _dist(monkeypatch)
    monkeypatch.setattr(handoff, "_has", lambda m: m == "rapidocr_onnxruntime")
    assert handoff.requirement() == "qbtapp-kicad-mcp[image]==1.2.3"


@pytest.mark.parametrize("argv, switch, pcbnew", [
    (["--help"], None, False), ([], "0", False), ([], None, True)])
def test_stays_here_when_not_needed(monkeypatch, argv, switch, pcbnew):
    if switch:
        monkeypatch.setenv(handoff.ENV_SWITCH, switch)
    monkeypatch.setattr(handoff, "_has", lambda module: pcbnew)
    monkeypatch.setattr(handoff, "kicad_environment", lambda: pytest.fail("not needed"))
    assert handoff.hand_off(argv) is None


def test_a_failure_leaves_a_limited_server_and_says_why(monkeypatch, capsys):
    def broken():
        raise RuntimeError("no KiCad here")

    monkeypatch.setattr(handoff, "kicad_environment", broken)
    assert handoff.hand_off([]) is None
    out, err = capsys.readouterr()
    assert out == "" and "no KiCad here" in err
    assert handoff.failure == "no KiCad here"


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_runs_the_same_arguments_once(monkeypatch, platform):
    calls = []
    monkeypatch.setattr(handoff, "kicad_environment", lambda: Path("kpy"))
    monkeypatch.setattr(handoff.sys, "platform", platform)
    monkeypatch.setattr(handoff.signal, "signal", lambda *a: None)
    monkeypatch.setattr(handoff.subprocess, "call", lambda c, env, **kw: calls.append((c, env)) or 7)
    monkeypatch.setattr(handoff, "_window_flags", lambda: 0)

    def execve(path, command, env):
        calls.append((command, env))
        raise SystemExit(7)

    monkeypatch.setattr(handoff.os, "execve", execve)
    try:
        code = handoff.hand_off(["--compact"])
    except SystemExit as stop:
        code = stop.code
    assert code == 7
    ((command, env),) = calls
    assert command == ["kpy", "-m", "kicad_mcp", "--compact"]
    assert env[handoff.ENV_SWITCH] == "0"


def _fake_kicad(monkeypatch, tmp_path):
    base = tmp_path / "kicad-python"
    base.write_text("")
    _dist(monkeypatch)
    monkeypatch.setattr(handoff, "find_install", lambda: SimpleNamespace(python_path=base))
    monkeypatch.setattr(handoff, "user_cache_root", lambda: tmp_path / "cache")


def test_environment_is_built_once(monkeypatch, tmp_path, capsys):
    _fake_kicad(monkeypatch, tmp_path)
    monkeypatch.setenv("UV", "uv")
    runs = []

    def run(*command):
        runs.append([str(c) for c in command])
        if command[1] == "venv":
            python = handoff._python_in(command[-1])
            python.parent.mkdir(parents=True)
            python.write_text("")

    monkeypatch.setattr(handoff, "_run", run)
    first = handoff.kicad_environment()
    assert first.is_file()
    assert runs[1][-1] == "qbtapp-kicad-mcp==1.2.3"
    assert handoff.kicad_environment() == first
    assert len(runs) == 3
    assert capsys.readouterr().out == ""


def test_a_failed_build_leaves_nothing_behind(monkeypatch, tmp_path):
    _fake_kicad(monkeypatch, tmp_path)
    monkeypatch.setattr(handoff.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a, 1, stdout=b"offline"))
    with pytest.raises(RuntimeError, match="offline"):
        handoff.kicad_environment()
    assert list((tmp_path / "cache" / "kicad-mcp" / "runtime").iterdir()) == []
