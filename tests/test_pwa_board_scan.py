"""PWA Camera WHIP relay adapter; no phone or MediaMTX required for these checks."""
from urllib.parse import parse_qs, urlsplit

import pytest
from kicad_mcp import board_scan
from kicad_mcp.errors import ToolInputError


def test_pwa_decoder_uses_same_pipeline(tmp_path):
    rtmp = board_scan.Session(tmp_path, "127.0.0.1", 1935, 60, "ffmpeg")
    pwa = board_scan.Session(tmp_path, "127.0.0.1", 1935, 60, "ffmpeg", "pwa",
                             "https://relay.example:8889/pcb/whip", 8555)
    a, b = rtmp._command(), pwa._command()
    assert "-listen" in a and "-listen" not in b
    assert a[a.index("-i") + 1] == "rtmp://127.0.0.1:1935/live/iphone"
    assert b[b.index("-i") + 1] == "rtsp://127.0.0.1:8555/pcb"
    assert b[b.index("-rtsp_transport") + 1] == "tcp"
    assert a[a.index("-map"):] == b[b.index("-map"):]
    assert pwa.status()["source"] == "pwa"
    assert pwa.status()["destination"].startswith("https://")


@pytest.mark.parametrize("endpoint", [None, "http://host/pcb/whip",
    "https://host/wrong/whip", "https://user:pass@host/pcb/whip",
    "https://host/pcb/whip?token=secret", "https://host:99999/pcb/whip",
    "https://host:0/pcb/whip"])
def test_endpoint_rejects_bad_inputs(endpoint):
    with pytest.raises(ToolInputError):
        board_scan._pwa_endpoint(endpoint)


def test_pwa_guide():
    endpoint = "https://relay.example:8889/pcb/whip"
    assert board_scan._pwa_endpoint(endpoint) == endpoint
    guide = board_scan.pwa_guide(endpoint)
    link = next(s for s in guide["phone_app"] if board_scan.PWA_URL in s).split()[-1]
    assert link.startswith(board_scan.PWA_URL + "#")
    assert parse_qs(urlsplit(link).fragment) == {"whip": [endpoint]}  # as the PWA reads it
    assert any("127.0.0.1:8554/pcb" in s for s in guide["computer"])


def test_stopped_session_never_launches_decoder(tmp_path, monkeypatch):
    s = board_scan.Session(tmp_path, "127.0.0.1", 1935, 60, "ffmpeg",
                           "pwa", "https://relay.example/pcb/whip")
    s.stopping = True
    def forbidden(*args, **kwargs):
        pytest.fail("A stopped session launched a decoder")
    monkeypatch.setattr(board_scan.subprocess, "Popen", forbidden)
    s._launch()
