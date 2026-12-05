"""The alert shown on the PC: it must reach the screen, and never break the tool."""

from __future__ import annotations

import pytest

from kicad_mcp import notify


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.delenv("KICAD_MCP_NOTIFY", raising=False)
    monkeypatch.setattr(notify.subprocess, "Popen", lambda args, **kwargs: calls.append((args, kwargs)))
    return calls


def test_windows_opens_a_message_box_in_its_own_process(monkeypatch, spawned):
    monkeypatch.setattr(notify.sys, "platform", "win32")
    assert notify.show("Title", 'say "hi"') is True
    [(args, kwargs)] = spawned
    assert "MessageBoxW" in args[2]
    assert args[-2:] == ["Title", 'say "hi"']
    assert kwargs["stdin"] == kwargs["stdout"] == notify.subprocess.DEVNULL


def test_macos_passes_the_text_as_arguments(monkeypatch, spawned):
    monkeypatch.setattr(notify.sys, "platform", "darwin")
    assert notify.show("Title", "Body") is True
    args = spawned[0][0]
    assert args[0] == "osascript"
    assert args[-2:] == ["Title", "Body"]


def test_linux_uses_notify_send(monkeypatch, spawned):
    monkeypatch.setattr(notify.sys, "platform", "linux")
    monkeypatch.setattr(notify.shutil, "which", lambda name: "/usr/bin/notify-send")
    assert notify.show("Title", "Body") is True
    assert spawned[0][0][-2:] == ["Title", "Body"]


def test_linux_without_notify_send_reports_not_shown(monkeypatch, spawned):
    monkeypatch.setattr(notify.sys, "platform", "linux")
    monkeypatch.setattr(notify.shutil, "which", lambda name: None)
    assert notify.show("Title", "Body") is False
    assert spawned == []


def test_it_can_be_switched_off(monkeypatch, spawned):
    monkeypatch.setenv("KICAD_MCP_NOTIFY", "0")
    assert notify.show("Title", "Body") is False
    assert spawned == []


def test_a_failed_spawn_is_not_an_error(monkeypatch, spawned):
    def fail(*args, **kwargs):
        raise OSError("no")
    monkeypatch.setattr(notify.subprocess, "Popen", fail)
    monkeypatch.setattr(notify.sys, "platform", "win32")
    assert notify.show("Title", "Body") is False
