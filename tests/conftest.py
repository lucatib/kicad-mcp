"""Test-session setup shared by every test module."""

from __future__ import annotations

import functools
import os
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest

# OpenBLAS reserves ~30 MB per core in every process that imports numpy, and
# nothing here does linear algebra. Read when numpy loads, so set before that.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")


def _open_no_windows() -> None:
    """Hide the console of everything the suite starts on Windows.

    On KiCad's pythonw.exe this process has no console to share, so each of
    xdist's workers and every ffmpeg, git or kicad-cli a test runs would open a
    window of its own in front of the developer's work.
    """
    start = subprocess.Popen.__init__

    @functools.wraps(start)
    def hidden(self, *args, creationflags=0, **kwargs):
        if not creationflags & (subprocess.CREATE_NEW_CONSOLE | subprocess.DETACHED_PROCESS):
            creationflags |= subprocess.CREATE_NO_WINDOW
        start(self, *args, creationflags=creationflags, **kwargs)

    subprocess.Popen.__init__ = hidden


if os.name == "nt":
    _open_no_windows()

#: The stock libraries the tests' sheets and boards use. A part from a library
#: missing here gets a "library not found" warning from ERC or DRC.
SYMBOL_LIBS = ("Connector", "Connector_Generic", "Converter_ACDC", "Device", "Diode", "RF_Module", "Regulator_Linear",
               "Simulation_SPICE", "Switch", "Transistor_BJT", "Transistor_FET", "Valve", "power")
FOOTPRINT_LIBS = ("Capacitor_SMD", "Capacitor_THT", "Connector_PinHeader_2.54mm", "Converter_ACDC", "Diode_SMD",
                  "Diode_THT", "LED_SMD", "Package_QFP", "Package_SO", "Package_TO_SOT_SMD", "Potentiometer_THT",
                  "RF_Module", "Resistor_SMD", "Resistor_THT", "TerminalBlock_Phoenix", "Valve")


def _table(kind: str, folder: Path, names, suffix: str) -> str:
    rows = "".join(f'  (lib (name "{n}")(type "KiCad")(uri "{(folder / (n + suffix)).as_posix()}")'
                   f'(options "")(descr ""))\n' for n in names)
    return f"({kind}\n  (version 7)\n{rows})\n"


def _write_kicad_config(home: Path) -> None:
    from kicad_mcp.discovery import find_install  # noqa: PLC0415
    from kicad_mcp.errors import KicadMcpError  # noqa: PLC0415

    try:
        install = find_install()
    except KicadMcpError:
        return  # no KiCad here, and no test that runs it
    folder = home / f"{install.major}.0"
    folder.mkdir()
    # Otherwise KiCad speaks the system's language, and its reports with it.
    (folder / "kicad_common.json").write_text('{"system": {"language": "English"}}', encoding="utf-8")
    (folder / "sym-lib-table").write_text(
        _table("sym_lib_table", install.share_dir / "symbols", SYMBOL_LIBS, ".kicad_sym"), encoding="utf-8")
    (folder / "fp-lib-table").write_text(
        _table("fp_lib_table", install.share_dir / "footprints", FOOTPRINT_LIBS, ".pretty"), encoding="utf-8")


def pytest_configure(config):
    """Run KiCad on settings of the suite's own, not the developer's.

    With every stock library in the tables one ERC or DRC takes 1.8 GB, against
    250 MB with these few; and kicad-cli exports a board in 4 s instead of 0.3
    where the API server is enabled, as the live tools ask. xdist's workers
    inherit the variable.
    """
    if hasattr(config, "workerinput"):
        return
    home = Path(tempfile.mkdtemp(prefix="kicad-mcp-tests-"))
    config.add_cleanup(lambda: shutil.rmtree(home, ignore_errors=True))
    _write_kicad_config(home)
    os.environ["KICAD_CONFIG_HOME"] = str(home)


@pytest.hookimpl(tryfirst=True)
def pytest_sessionstart(session):
    """Point Windows' standard output handles at what fd 1 and 2 are now.

    A venv made on KiCad's Python runs pythonw.exe, where redirecting an fd
    leaves the handle behind. After pytest's capture it names a closed file, or
    whatever took its number since, and xdist then failed now and then to start
    its workers: "WinError 6", from duplicating stderr.
    """
    if os.name != "nt":
        return
    import ctypes  # noqa: PLC0415
    import msvcrt  # noqa: PLC0415
    set_handle = ctypes.windll.kernel32.SetStdHandle
    set_handle.argtypes = [ctypes.c_ulong, ctypes.c_void_p]
    for fd, which in ((1, -11), (2, -12)):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
        try:
            set_handle(which & 0xFFFFFFFF, msvcrt.get_osfhandle(fd))
        except OSError:
            pass  # fd closed: nothing to point at


try:
    import xdist  # noqa: F401 - only to know whether the hook below exists
except ImportError:  # pragma: no cover - xdist is a dev dependency
    pass
else:
    @pytest.hookimpl(tryfirst=True)
    def pytest_xdist_auto_num_workers(config):
        """Workers for `-n auto`: one per core, at most 8.

        The suite mostly waits on kicad-cli; a developer's PC should stay
        usable meanwhile.
        Answering here also skips xdist's own CPU detection, after which its
        workers die at startup on some Windows setups (an explicit `-n 8`
        works where `-n auto` fails).
        """
        return max(1, min(os.cpu_count() or 1, 8))


@pytest.fixture(autouse=True)
def _no_alerts_on_screen(monkeypatch):
    """Tests of failing edits must not open message boxes on the developer's PC."""
    from kicad_mcp import notify

    monkeypatch.setenv("KICAD_MCP_NOTIFY", "0")
    notify.waiting()
    monkeypatch.setattr(notify, "SERIES_QUIET", 0)  # alerts at once, not after a pause


@pytest.fixture(autouse=True)
def _no_open_kicad_project(monkeypatch):
    """Imports in mode 'auto' must not find, and add sheets to, the project open in the developer's KiCad."""
    from kicad_mcp.pdf import target

    monkeypatch.setattr(target, "_live_board", lambda: None)
    monkeypatch.setattr(target, "_running_titles", lambda: [])


# pytest-xdist starts its workers as subprocesses, and on Windows that fails
# with "WinError 6: invalid handle" when this process has no usable stdin, as
# under some CI runners and agent shells. Give it the null device instead;
# nothing in the suite reads stdin.
def _usable_stdin() -> bool:
    try:
        os.fstat(0)
    except OSError:
        return False
    if os.name == "nt":
        import ctypes  # noqa: PLC0415
        handle = ctypes.windll.kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
        return handle not in (0, -1, None) and ctypes.windll.kernel32.GetFileType(handle) != 0
    return True


if not _usable_stdin():
    _null = os.open(os.devnull, os.O_RDONLY)
    os.dup2(_null, 0)
    os.close(_null)
    if os.name == "nt":
        import ctypes
        import msvcrt

        # The CRT's fd 0 is not what subprocess passes on; the process's
        # standard handle is.
        ctypes.windll.kernel32.SetStdHandle(-10, msvcrt.get_osfhandle(0))
