"""PWA Camera's temporary way in: downloads for each system, settings, and programs that end with the server."""
import hashlib
import io
import json
import subprocess
import sys
import tarfile
import time
import zipfile

import pytest

from kicad_mcp import board_scan, phone_relay
from kicad_mcp.errors import ToolInputError


@pytest.mark.parametrize("system,machine,mediamtx,cloudflared", [
    ("win32", "AMD64", "mediamtx_v1.2.3_windows_amd64.zip", "cloudflared-windows-amd64.exe"),
    ("win32", "ARM64", "mediamtx_v1.2.3_windows_amd64.zip", "cloudflared-windows-amd64.exe"),
    ("darwin", "arm64", "mediamtx_v1.2.3_darwin_arm64.tar.gz", "cloudflared-darwin-arm64.tgz"),
    ("darwin", "x86_64", "mediamtx_v1.2.3_darwin_amd64.tar.gz", "cloudflared-darwin-amd64.tgz"),
    ("linux", "x86_64", "mediamtx_v1.2.3_linux_amd64.tar.gz", "cloudflared-linux-amd64"),
    ("linux", "aarch64", "mediamtx_v1.2.3_linux_arm64.tar.gz", "cloudflared-linux-arm64"),
])
def test_downloads_for_each_system(monkeypatch, system, machine, mediamtx, cloudflared):
    monkeypatch.setattr(phone_relay.sys, "platform", system)
    monkeypatch.setattr(phone_relay.platform, "machine", lambda: machine)
    assert phone_relay._asset("mediamtx", "v1.2.3") == mediamtx
    assert phone_relay._asset("cloudflared", "2026.1.0") == cloudflared


def test_an_unknown_processor_is_said(monkeypatch):
    monkeypatch.setattr(phone_relay.sys, "platform", "linux")
    monkeypatch.setattr(phone_relay.platform, "machine", lambda: "riscv64")
    with pytest.raises(ToolInputError):
        phone_relay._asset("cloudflared", "1")


def _github(monkeypatch, name, wanted, payload, digest=None):
    release = {"tag_name": "v1.0.0", "assets": [{
        "name": wanted, "browser_download_url": "https://example/file",
        "digest": "sha256:" + (digest or hashlib.sha256(payload).hexdigest())}]}
    monkeypatch.setattr(phone_relay, "_asset", lambda *a: wanted)
    monkeypatch.setattr(phone_relay, "_open", lambda url, *a: io.BytesIO(
        json.dumps(release).encode() if "api.github.com" in url else payload))


@pytest.mark.parametrize("wanted", ["x.zip", "x.tar.gz", "plain"])
def test_install_unpacks_only_the_program(tmp_path, monkeypatch, wanted):
    monkeypatch.setenv("KICAD_MCP_PHONE_RELAY_HOME", str(tmp_path))
    monkeypatch.delenv("KICAD_MCP_MEDIAMTX", raising=False)
    exe, box = phone_relay._exe("mediamtx"), io.BytesIO()
    if wanted == "x.zip":
        with zipfile.ZipFile(box, "w") as z:
            z.writestr(exe, b"program")
            z.writestr("../outside", b"no")
    elif wanted == "x.tar.gz":
        with tarfile.open(fileobj=box, mode="w:gz") as t:
            for name, data in (("../outside", b"no"), (exe, b"program")):
                info = tarfile.TarInfo(name)
                info.size = len(data)
                t.addfile(info, io.BytesIO(data))
    else:
        box.write(b"program")
    _github(monkeypatch, "mediamtx", wanted, box.getvalue())
    out = phone_relay._install("mediamtx", False, 5)
    assert out["installed"] and phone_relay.find("mediamtx") == out["path"]
    assert [p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()] == [b"program"]
    assert phone_relay._install("mediamtx", False, 5)["installed"] is False


def test_a_wrong_checksum_installs_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("KICAD_MCP_PHONE_RELAY_HOME", str(tmp_path))
    _github(monkeypatch, "cloudflared", "plain", b"tampered", digest="0" * 64)
    with pytest.raises(ToolInputError, match="SHA-256"):
        phone_relay._install("cloudflared", False, 5)
    assert not list(tmp_path.rglob("*"))


def test_only_the_video_port_is_open_to_the_network():
    c = json.loads(phone_relay.config("pcb-secret", "192.168.1.20", 1000, 1001, 8189))
    assert c["webrtcAddress"] == "127.0.0.1:1000" and c["rtspAddress"] == "127.0.0.1:1001"
    assert c["webrtcLocalUDPAddress"] == "192.168.1.20:8189"
    assert not any(c[k] for k in ("rtmp", "hls", "srt", "moq"))
    assert list(c["paths"]) == ["pcb-secret"]
    assert {p["path"] for u in c["authInternalUsers"] for p in u["permissions"]} == {"pcb-secret"}


_TICK = "import time,sys\nwhile True:\n open(sys.argv[1],'w').write(str(time.time())); time.sleep(.05)"


def _beats(file) -> bool:
    before = file.read_text() if file.exists() else ""
    time.sleep(0.6)
    return file.exists() and file.read_text() != before


def test_stopping_ends_the_program(tmp_path):
    beat = tmp_path / "beat"
    program = phone_relay._Program("tick", [sys.executable, "-c", _TICK, str(beat)], tmp_path)
    deadline = time.monotonic() + 15
    while not _beats(beat) and time.monotonic() < deadline:
        pass
    assert program.alive()
    program.stop()
    assert not program.alive() and not _beats(beat)


def test_a_killed_server_takes_its_programs_with_it(tmp_path):
    beat = tmp_path / "beat"
    code = ("import sys,time; from pathlib import Path; from kicad_mcp import phone_relay as p; "
            "p._Program('tick', [sys.executable, '-c', sys.argv[1], sys.argv[2]], Path('.')); time.sleep(60)")
    server = subprocess.Popen([sys.executable, "-c", code, _TICK, str(beat)], cwd=tmp_path)
    try:
        deadline = time.monotonic() + 20
        while not _beats(beat) and time.monotonic() < deadline:
            pass
        assert _beats(beat)
    finally:
        server.kill()
        server.wait()
    deadline = time.monotonic() + 10
    while _beats(beat):
        assert time.monotonic() < deadline, "the program outlived its server"


def test_a_scan_opens_and_closes_its_relay(tmp_path, monkeypatch):
    pytest.importorskip("cv2")

    class Fake:
        endpoint, path, rtsp_port, stops = "https://a-b.trycloudflare.com/pcb-1/whip", "pcb-1", 4321, 0

        def __init__(self, address):
            pass

        def failure(self):
            return None

        def stop(self):
            Fake.stops += 1

    monkeypatch.delenv("KICAD_MCP_WHIP_ENDPOINT", raising=False)
    monkeypatch.setattr(phone_relay, "Relay", Fake)
    monkeypatch.setattr(board_scan, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(board_scan.Session, "_launch", lambda self: None)
    out = board_scan.start(str(tmp_path), "127.0.0.1", source="pwa")
    assert out["destination"] == Fake.endpoint and out["rtsp_url"] == "rtsp://127.0.0.1:4321/pcb-1"
    assert not Fake.stops
    board_scan.stop(out["session_id"])
    assert Fake.stops


def test_without_the_programs_the_remedy_is_to_install_them(tmp_path, monkeypatch):
    monkeypatch.setattr(phone_relay, "find", lambda name: None)
    with pytest.raises(ToolInputError) as e:
        phone_relay.Relay("127.0.0.1")
    assert "install_phone_relay" in e.value.as_dict()["remedy"]
