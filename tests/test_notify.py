"""The alert shown on the PC: it must reach the screen, and never break the tool."""

from __future__ import annotations

import time

import pytest

from kicad_mcp import notify


class Alert:
    """An alert's process: on screen until closed."""
    open = True

    def poll(self):
        return None if self.open else 0


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setenv("KICAD_MCP_NOTIFY", "1")
    monkeypatch.setattr(notify.subprocess, "Popen", lambda args, **kwargs: calls.append((args, kwargs)) or Alert())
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
    monkeypatch.setattr(notify.shutil, "which", lambda name: name if name == "notify-send" else None)
    assert notify.show("Title", "Body") is True
    assert spawned[0][0] == ["notify-send", "-u", "critical", "-t", "0", "Title", "Body"]


def test_linux_falls_back_on_spawn_failure(monkeypatch, spawned):
    monkeypatch.setattr(notify.sys, "platform", "linux")
    monkeypatch.setattr(notify.shutil, "which", lambda name: name)

    def launch(args, **kwargs):
        spawned.append(args[0])
        if args[0] != "notify-send":
            raise OSError
        return Alert()

    monkeypatch.setattr(notify.subprocess, "Popen", launch)
    assert notify.show("Title", "Body")
    assert spawned == ["zenity", "kdialog", "notify-send"]


@pytest.mark.parametrize("helper", ["zenity", "kdialog"])
def test_linux_dialog_suppresses_repeats_until_closed(monkeypatch, series, helper):
    monkeypatch.setattr(notify.sys, "platform", "linux")
    monkeypatch.setattr(notify.shutil, "which", lambda name: name if name == helper else None)
    edit, flush, alerts = series
    edit()
    flush()
    edit()
    flush()
    assert len(alerts) == 1
    alerts[0][1].open = False
    edit()
    flush()
    assert len(alerts) == 2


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


# --- one alert per series of schematic edits ---------------------------------


@pytest.fixture
def series(monkeypatch, tmp_path):
    """(edit, flush, alerts): alerts holds [message, process] of each one put up."""
    monkeypatch.setenv("KICAD_MCP_NOTIFY", "1")
    monkeypatch.setattr(notify.sys, "platform", "win32")
    monkeypatch.setattr(notify, "SERIES_QUIET", 60)
    monkeypatch.setattr(notify, "_SERIES", notify._Series())
    alerts = []

    def popen(args, **kwargs):
        alerts.append((args[-1], Alert()))
        return alerts[-1][1]

    monkeypatch.setattr(notify.subprocess, "Popen", popen)

    def edit(name="a"):
        path = tmp_path / f"{name}.kicad_sch"
        path.with_name(f"~{path.name}.lck").touch()
        return notify.schematic_notice([path])["kicad_reload"]

    yield edit, lambda: notify._SERIES.flush(), alerts
    notify._SERIES.flush()


def test_a_series_of_edits_gives_one_alert_naming_every_file(series):
    edit, flush, alerts = series
    for name in ("a", "a", "b"):
        reload = edit(name)
        assert reload["alert_shown"] is True and f"{name}.kicad_sch" in reload["message"]
    assert alerts == []  # the series may go on
    flush()
    [(message, _)] = alerts
    assert "a.kicad_sch, b.kicad_sch" in message


def test_no_second_alert_while_one_for_the_file_is_on_screen(series):
    edit, flush, alerts = series
    edit(), flush(), edit(), flush()
    assert len(alerts) == 1
    edit(), edit("b"), flush()
    assert len(alerts) == 2 and "a.kicad_sch" not in alerts[1][0]  # only the file not yet named


def test_edits_after_the_alert_was_closed_are_announced(series):
    edit, flush, alerts = series
    edit(), flush()
    alerts[0][1].open = False
    edit(), flush()
    assert len(alerts) == 2


def test_a_schematic_closed_before_the_alert_needs_none(series, tmp_path):
    edit, flush, alerts = series
    edit()
    (tmp_path / "~a.kicad_sch.lck").unlink()
    flush()
    assert alerts == []


def test_the_alert_goes_up_by_itself_after_a_pause(series, monkeypatch):
    edit, _, alerts = series
    monkeypatch.setattr(notify, "SERIES_QUIET", 0.3)
    edit(), edit(), edit()
    deadline = time.monotonic() + 10
    while not alerts and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.5)
    assert len(alerts) == 1


def test_switched_off_alerts_are_not_claimed(series, monkeypatch):
    edit, flush, alerts = series
    monkeypatch.setenv("KICAD_MCP_NOTIFY", "0")
    assert edit()["alert_shown"] is False
    flush()
    assert alerts == []


# --- dialogs, or the model -----------------------------------------------------


@pytest.fixture
def choice(monkeypatch, tmp_path, spawned):
    monkeypatch.delenv("KICAD_MCP_NOTIFY")
    monkeypatch.setenv("KICAD_MCP_SETTINGS", str(tmp_path / "new" / "settings.json"))
    monkeypatch.setattr(notify.sys, "platform", "win32")
    notify.waiting()
    return spawned


def test_dialogs_are_shown_only_once_enabled_and_the_choice_is_kept(choice):
    assert notify.show("Title", "Body") is False and choice == []
    assert notify.enable(True)["dialogs"] is True
    assert notify.show("Title", "Body") is True and len(choice) == 1
    assert notify.enable(False)["dialogs"] is False
    assert notify.show("Title", "Body") is False


def test_without_dialogs_the_next_result_carries_the_message_once(choice):
    from kicad_mcp import server
    tool = server.tool_result(lambda: {"ok": True})
    notify.tell("Title", "The stream stopped.")
    assert tool() == {"ok": True, "pass_on_to_the_user": ["The stream stopped."]}
    assert tool() == {"ok": True}
    notify.enable(True)
    notify.tell("Title", "The stream stopped.")
    assert tool() == {"ok": True} and len(choice) == 1


def test_the_variable_wins_over_the_saved_choice(choice, monkeypatch):
    monkeypatch.setenv("KICAD_MCP_NOTIFY", "0")
    out = notify.enable(True)
    assert out["dialogs"] is False and "KICAD_MCP_NOTIFY" in out["note"]


def test_a_broken_settings_file_leaves_dialogs_off(choice, tmp_path):
    (tmp_path / "new").mkdir()
    (tmp_path / "new" / "settings.json").write_text("[1", encoding="utf-8")
    assert notify.dialogs() is False
