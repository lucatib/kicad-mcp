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
    guide = board_scan.pwa_guide(endpoint, own_relay=True)
    link = next(s for s in guide["phone_app"] if board_scan.PWA_URL in s).split()[-1]
    assert link.startswith(board_scan.PWA_URL + "#")
    assert parse_qs(urlsplit(link).fragment) == {"whip": [endpoint]}  # as the PWA reads it
    assert any("127.0.0.1:8554/pcb" in s for s in guide["computer"])


def test_start_gives_a_qr_code_the_phone_can_read(tmp_path, monkeypatch):
    cv2 = pytest.importorskip("cv2")
    monkeypatch.setattr(board_scan, "find_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(board_scan.Session, "_launch", lambda self: None)
    endpoint = "https://192.168.1.20:8889/pcb/whip"
    out = board_scan.start(str(tmp_path), "127.0.0.1", source="pwa", whip_endpoint=endpoint)
    try:
        text, *_ = cv2.QRCodeDetector().detectAndDecode(cv2.imread(out["qr_code"]))
        assert text.startswith(board_scan.PWA_URL + "#")
        assert parse_qs(urlsplit(text).fragment) == {"whip": [endpoint]}
        assert out["qr_code_on_screen"] is False  # dialogs are off unless asked for
    finally:
        board_scan.stop(out["session_id"])


def test_stopped_session_never_launches_decoder(tmp_path, monkeypatch):
    s = board_scan.Session(tmp_path, "127.0.0.1", 1935, 60, "ffmpeg",
                           "pwa", "https://relay.example/pcb/whip")
    s.stopping = True
    def forbidden(*args, **kwargs):
        pytest.fail("A stopped session launched a decoder")
    monkeypatch.setattr(board_scan.subprocess, "Popen", forbidden)
    s._launch()
