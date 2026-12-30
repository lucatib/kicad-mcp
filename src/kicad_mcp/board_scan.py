"""Live board photography from RTMP or PWA Camera via a local WHIP/RTSP relay.

    phone (e.g. AnyCamera RTMP Streamer) -> private LAN -> FFmpeg in RTMP listen mode
        -> 5 frames a second, lossless BMP on a pipe -> newest frame kept
        -> capture: a fresh burst of 5, ranked by the variance of the Laplacian
        -> operator review -> front-NNN.png / back-NNN.png and manifest.json
        -> or board_guide grabs close-ups while the phone moves over the board -> guided/<face>-NNN.png

A sharpness score only ranks a burst: glare and silkscreen edges can score well
while markings stay unreadable, so every candidate is reviewed before it is
kept. Capture changes no schematic or board. Local (stdio) sessions only: the
RTMP listener is unencrypted, or PWA Camera uses an independently configured local relay.
"""
from __future__ import annotations

import atexit
import ipaddress
import json
import math
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode, urlsplit

from . import access, notify, phone_relay
from .errors import ToolInputError

SCHEMA = 1
FACES = ("front", "back")
APP, STREAM = "live", "iphone"
PWA_PATH = "pcb"
PWA_URL = "https://lucatib.github.io/pwa-camera/"
SAMPLE_HZ = 5
BURST = 5
BURST_TIMEOUT_S = 3.0
SLOW_TIMEOUT_S = 12.0     # a 4K stream can decode one frame a second: wait longer, and make do with fewer
SLOW_BURST = 3
SWEEP_S = (5, 40)         # a lamp moved round the board, one frame a second
FIRST_FRAME_S = 60
STALE_S = 5.0
MAX_LONG, MAX_SHORT = 3840, 2160
MIN_FREE_BYTES = 200 * 1024 * 1024   # several 4K pictures with their revisions
WORKING_WIDTH = 1280      # sharpness is measured at one scale throughout a burst
PREVIEW_WIDTH = 1600
_INSTALL_REMEDY = ("Install FFmpeg (Windows: winget install Gyan.FFmpeg; macOS: brew install ffmpeg; "
                   "Debian: apt install ffmpeg) or set KICAD_MCP_FFMPEG to its executable.")


def guide(destination: str = f"rtmp://<this computer's LAN address>:1935/{APP}/{STREAM}",
          port: int = 1935) -> dict:
    """How to set up the computer and the phone, and how to get the sharpest, most readable pictures."""
    return {
        "computer": [
            "FFmpeg: Windows `winget install Gyan.FFmpeg`, macOS `brew install ffmpeg`, "
            "Debian/Ubuntu `sudo apt install ffmpeg` (or set KICAD_MCP_FFMPEG to its executable).",
            'OpenCV for the server: pip install -e ".[image]".',
            f"Allow inbound TCP {port} on the private network only (Windows asks the first time FFmpeg "
            "listens: tick Private, not Public). Nothing changes firewall rules automatically.",
            "Connect the computer by cable or 5 GHz Wi-Fi, on the same network as the phone.",
        ],
        "phone_app": [
            "AnyCamera RTMP Streamer (iOS), tested on iPhone: it streams every camera mode the phone "
            "has. Any RTMP publisher works, e.g. Larix Broadcaster (iOS and Android).",
            f"Add a connection with URL {destination}; apps that ask separately take server "
            f"rtmp://<address>:{port}/{APP} and stream key {STREAM}.",
        ],
        "stream_settings": [
            "Rear main camera (1x), or the 2x/3x telephoto from further away: less distortion at the edges.",
            "Resolution 3840 x 2160 (4K); 1920 x 1080 if frames stall on a slow network.",
            "Codec H.264, not HEVC; 25 or 30 fps; keyframe interval 1 s.",
            "Bitrate 25-40 Mbit/s at 4K, 10-15 Mbit/s at 1080p: low bitrate blurs fine silkscreen first.",
            "Audio off, overlays and watermarks off, video stabilisation off (it resamples the picture).",
            "Keep the phone from locking its screen while streaming.",
        ],
        "taking_the_picture": [
            "Put the phone on a stand or tripod, lens parallel to the board, square above its centre: "
            "a tilted view distorts the scale.",
            "Fill the frame with the whole board, with a small margin; the central half is what is scored.",
            "Diffuse light: two lamps at about 45 degrees on either side, or daylight from a window; "
            "never the phone's flash or a single lamp straight above (glare on solder mask and pads).",
            "Tap and hold on the board to lock focus and exposure, so they do not hunt between frames.",
            "Lay a ruler, or a part of known size, in the board plane; give its two ends and the length "
            "as scale_points and length_mm when you accept the face. Re-measure after any zoom or move.",
            "Wait until board_scan_status shows a steady stream, keep still, then capture_board_face. "
            "Look at the preview at full size: accept only when the smallest markings are readable.",
            "Name two or more points visible on both faces (mounting holes, through-hole pins) and give "
            "them as landmarks, with the same names on both faces.",
            "Flip the board for the back without moving the phone, keeping the same orientation "
            "(e.g. connector to the left), so the faces line up later.",
            "For close-ups (guide_board_face) then take the phone close and move it over the board: about 8 cm "
            "on a 41 x 63 mm board.",
        ],
    }


def _pwa_endpoint(endpoint: str | None) -> str:
    """The phone publishes over HTTPS; FFmpeg only reads the local relay."""
    try:
        url = urlsplit(endpoint or "")
        if (url.scheme == "https" and url.hostname and url.username is None and url.password is None
                and url.path == f"/{PWA_PATH}/whip" and not url.query and not url.fragment
                and not any(c.isspace() for c in endpoint or "")):
            if url.port is None or 1 <= url.port <= 65535:
                return endpoint
    except ValueError:
        pass
    raise ToolInputError("PWA Camera requires an HTTPS WHIP endpoint ending in /pcb/whip.",
                         remedy="Configure MediaMTX as described in docs/undocumented-boards.md.")


def _pwa_link(destination: str) -> str:
    return f"{PWA_URL}#{urlencode({'whip': destination})}"


def qr_png(text: str) -> bytes:
    """A QR code to scan off the screen, with the white margin readers need."""
    cv2, np = _cv()
    code = cv2.QRCodeEncoder.create().encode(text)
    dark = np.argwhere(code == 0)
    (top, left), (bottom, right) = dark.min(axis=0), dark.max(axis=0)
    code = cv2.copyMakeBorder(code[top:bottom + 1, left:right + 1], 4, 4, 4, 4, cv2.BORDER_CONSTANT, value=255)
    return cv2.imencode(".png", cv2.resize(code, None, fx=10, fy=10, interpolation=cv2.INTER_NEAREST))[1].tobytes()


def pwa_guide(destination: str = "https://<relay-host>:8889/pcb/whip",
              rtsp_port: int = 8554, own_relay: bool = False) -> dict:
    setup = guide()
    setup["computer"] = [
        setup["computer"][0], setup["computer"][1],
        "Without a whip_endpoint, start_board_scan opens the way in by itself: call install_phone_relay once "
        "(MediaMTX, for Windows, macOS and Linux). There is no certificate to make or install. "
        "It needs the internet. On one network the video goes straight to this computer; from another one, or on "
        "mobile data, it comes through an SSH tunnel (srv.us or localhost.run), with fewer frames a second.",
        "If board_scan_status says through_tunnel on the same network, allow MediaMTX in this computer's firewall "
        f"(UDP {phone_relay.ICE_PORT}, private network) for the direct, faster way.",
    ] if not own_relay else [
        setup["computer"][0], setup["computer"][1],
        "Start a trusted local MediaMTX relay with HTTPS WHIP, CORS for https://lucatib.github.io "
        "and RTSP bound to loopback. See docs/undocumented-boards.md for configuration.",
        f"FFmpeg will read rtsp://127.0.0.1:{rtsp_port}/{PWA_PATH}; it will not open an RTMP listener.",
        "Allow HTTPS and WebRTC ICE only from the phone on the trusted LAN; do not expose this receiver publicly.",
    ]
    camera_url = PWA_URL
    if destination != "https://<relay-host>:8889/pcb/whip":
        camera_url = _pwa_link(destination)
    setup["phone_app"] = [
        f"Scan the QR code start_board_scan shows with the phone's own camera, or open {camera_url}",
        "Confirm the computer's address and allow the camera: streaming starts by itself.",
        "With PWA Camera already open, Start with QR reads the same code.",
        *(["The HTTPS certificate must be trusted by the phone."]
          if own_relay else ["Each scan has a new address: scan its QR code again."]),
        "Wait for LIVE on the phone and for board_scan_status to show streaming.",
    ]
    setup["stream_settings"] = [
        "Prefer the rear or macro-capable lens, lock focus and exposure if available.",
        "PWA Camera asks for Full HD at 30 fps; its next version, not published yet, asks for 4K by default, "
        "with Full HD as a choice in Settings. Actual resolution and rate depend on the browser.",
        "The browser negotiates the codec; preview filters do not alter the streamed video.",
    ]
    return setup


def _cv():
    try:
        import cv2  # noqa: PLC0415
        import numpy as np  # noqa: PLC0415
    except ImportError as exc:
        raise ToolInputError("OpenCV is not installed, so frames cannot be ranked.",
                             remedy='Install the image extra: pip install -e ".[image]".') from exc
    return cv2, np


def find_ffmpeg() -> str | None:
    return os.environ.get("KICAD_MCP_FFMPEG") or shutil.which("ffmpeg")


# --- image quality -------------------------------------------------------------------


def _gray(img):
    cv2, _ = _cv()
    return img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)


def sharpness(img) -> float:
    """Variance of the Laplacian of the central region (half of each side), where the board is framed."""
    cv2, _ = _cv()
    g = _gray(img)
    h, w = g.shape
    g = g[h // 4: h - h // 4, w // 4: w - w // 4]
    if g.shape[1] > WORKING_WIDTH // 2:
        f = (WORKING_WIDTH // 2) / g.shape[1]
        g = cv2.resize(g, (WORKING_WIDTH // 2, max(1, round(g.shape[0] * f))), interpolation=cv2.INTER_AREA)
    return float(cv2.Laplacian(g, cv2.CV_64F).var())


def rank(frames) -> tuple[int, list[float]]:
    """Index of the sharpest frame (the newest on a tie) and every frame's score."""
    scores = [sharpness(f) for f in frames]
    best = max(range(len(scores)), key=lambda i: (scores[i], i))
    return best, scores


def warnings(frames, scores) -> list[str]:
    """What may spoil the picture although it scores well."""
    _, np = _cv()
    g = _gray(frames[max(range(len(scores)), key=lambda i: (scores[i], i))])
    out = []
    if float(np.mean(g >= 250)) > 0.01:
        out.append("clipped_highlights")
    if float(np.mean(g)) < 40:
        out.append("dark")
    if len(scores) > 1 and max(scores) > 2.5 * max(min(scores), 1e-9):
        out.append("motion")
    return out


def scale(points, length_mm: float, size: tuple[int, int]) -> float:
    """Millimetres per pixel from two points [[x, y], [x, y]] a known distance apart on the board."""
    w, h = size
    try:
        (x1, y1), (x2, y2) = [(float(p[0]), float(p[1])) for p in points]
    except (TypeError, ValueError, IndexError) as exc:
        raise ToolInputError("scale_points must be two points [[x, y], [x, y]] in image pixels.") from exc
    if not all(0 <= x < w and 0 <= y < h for x, y in ((x1, y1), (x2, y2))):
        raise ToolInputError(f"A scale point lies outside the {w} x {h} image.",
                             remedy="Give pixel coordinates of the full-resolution picture.")
    if not (isinstance(length_mm, (int, float)) and math.isfinite(length_mm) and length_mm > 0):
        raise ToolInputError("length_mm must be a positive length in millimetres.")
    dist = math.hypot(x2 - x1, y2 - y1)
    if dist < 20:
        raise ToolInputError("The scale points are closer than 20 pixels: the scale would be imprecise.",
                             remedy="Pick two points far apart, such as the ends of a ruler on the board plane.")
    return length_mm / dist


def landmarks(points, size: tuple[int, int]) -> dict[str, list[float]]:
    """Named points {name: [x, y]} inside the picture, to line the two faces up later."""
    w, h = size
    if not isinstance(points, dict):
        raise ToolInputError('landmarks must be named points: {"hole top left": [x, y], ...}.')
    out = {}
    for name, point in points.items():
        try:
            x, y = (float(v) for v in point)
        except (TypeError, ValueError) as exc:
            raise ToolInputError(f"Landmark {name!r} must be [x, y] in image pixels.") from exc
        if not str(name).strip():
            raise ToolInputError("A landmark has no name: give the same name to the same point on both faces.")
        if not (0 <= x < w and 0 <= y < h):
            raise ToolInputError(f"Landmark {name!r} lies outside the {w} x {h} image.",
                                 remedy="Give pixel coordinates of the full-resolution picture.")
        out[str(name).strip()] = [x, y]
    return out


_landmarks = landmarks   # the name is also a parameter of review


def dropped(first: float, last: float, received: int) -> int:
    """Frames short of SAMPLE_HZ between a connection's first and last frame."""
    return max(0, round((last - first) * SAMPLE_HZ) + 1 - received)


def read_bmp_frames(stream):
    """Decoded frames from a stream of concatenated BMP files (FFmpeg's image2pipe)."""
    cv2, np = _cv()
    while True:
        head = _read_exactly(stream, 14)
        if head is None:
            return
        if head[:2] != b"BM":
            raise ValueError("the decoder sent something that is not a BMP frame")
        size = int.from_bytes(head[2:6], "little")
        rest = _read_exactly(stream, size - 14)
        if rest is None:
            return
        img = cv2.imdecode(np.frombuffer(head + rest, np.uint8), cv2.IMREAD_COLOR)
        if img is not None:
            yield img


def _read_exactly(stream, n: int) -> bytearray | None:
    # a pipe gives a few KB at a time: read(n) would set aside a whole 25 MB frame for each of them,
    # and a 4K stream would fall ever further behind
    buf = bytearray(n)
    view, done = memoryview(buf), 0
    while done < n:
        got = stream.readinto(view[done:])
        if not got:
            return None
        done += got
    return buf


def _jpeg(img, width: int = PREVIEW_WIDTH) -> tuple[bytes, tuple[int, int]]:
    cv2, _ = _cv()
    h, w = img.shape[:2]
    if w > width:
        img = cv2.resize(img, (width, round(h * width / w)), interpolation=cv2.INTER_AREA)
    ok, data = cv2.imencode(".jpg", img, [cv2.IMWRITE_JPEG_QUALITY, 85])
    return data.tobytes(), (img.shape[1], img.shape[0])


# --- storage -------------------------------------------------------------------------


def _write_atomic(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    temp = Path(name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


class Store:
    """Accepted faces: immutable numbered PNGs, and a manifest replaced only after an image is written."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)
        self.folder.mkdir(parents=True, exist_ok=True)
        self.manifest = self.folder / "manifest.json"
        if self.manifest.is_file():
            self.data = json.loads(self.manifest.read_text(encoding="utf-8"))
        else:
            self.data = {"schema": SCHEMA, "faces": {f: [] for f in FACES}, "active": {}}
        self.lock = threading.RLock()   # the guide saves from its own thread

    def accept(self, face: str, img, score: float, warnings: list[str], mm_per_px: float | None,
               scale: dict | None = None, landmarks: dict | None = None) -> dict:
        with self.lock:
            return self._accept(face, img, score, warnings, mm_per_px, scale, landmarks)

    def guided(self, face: str, img, info: dict) -> dict:
        """A close-up the guide took: kept beside the faces, never one of their revisions."""
        cv2, _ = _cv()
        with self.lock:
            (self.folder / "guided").mkdir(exist_ok=True)
            n = 1
            while (self.folder / (name := f"guided/{face}-{n:03d}.png")).exists():  # never overwrite one
                n += 1
            ok, png = cv2.imencode(".png", img)
            if not ok:
                raise ToolInputError("The picture could not be encoded as PNG.")
            _write_atomic(self.folder / name, png.tobytes())
            row = {"face": face, "file": name,
                   "captured": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   "dimensions": [int(img.shape[1]), int(img.shape[0])], **info}
            data = json.loads(json.dumps(self.data))
            data.setdefault("guided", []).append(row)
            _write_atomic(self.manifest, (json.dumps(data, indent=2) + "\n").encode("utf-8"))
            self.data = data
            return row

    def _accept(self, face, img, score, warnings, mm_per_px, scale, landmarks) -> dict:
        cv2, _ = _cv()
        revisions = self.data["faces"][face]
        revision = max((r["revision"] for r in revisions), default=0) + 1
        name = f"{face}-{revision:03d}.png"
        path = self.folder / name
        while path.exists():  # never overwrite an earlier picture
            revision += 1
            name = f"{face}-{revision:03d}.png"
            path = self.folder / name
        ok, png = cv2.imencode(".png", img)
        if not ok:
            raise ToolInputError("The picture could not be encoded as PNG.")
        _write_atomic(path, png.tobytes())
        row = {"face": face, "revision": revision, "file": name,
               "captured": datetime.now(timezone.utc).isoformat(timespec="seconds"),
               "dimensions": [int(img.shape[1]), int(img.shape[0])], "score": round(score, 2),
               "warnings": warnings, "mm_per_px": mm_per_px, "scale": scale, "landmarks": landmarks or {}}
        data = json.loads(json.dumps(self.data))
        data["faces"][face].append(row)
        data["active"][face] = revision
        _write_atomic(self.manifest, (json.dumps(data, indent=2) + "\n").encode("utf-8"))
        self.data = data
        return row

    def active(self) -> dict[str, dict]:
        out = {}
        for face, revision in self.data["active"].items():
            out[face] = next(r for r in self.data["faces"][face] if r["revision"] == revision)
        return out


# --- the session ---------------------------------------------------------------------


class Session:
    def __init__(self, folder: Path, address: str, port: int, duration_s: float, ffmpeg: str,
                 source: str = "rtmp", whip_endpoint: str | None = None, rtsp_port: int = 8554,
                 relay: phone_relay.Relay | None = None):
        self.id = uuid.uuid4().hex[:12]
        self.folder = folder
        self.address, self.port = address, port
        host = f"[{address}]" if ":" in address else address
        self.source = source
        self.relay = relay
        self.rtsp_port, self.rtsp_path = (relay.rtsp_port, relay.path) if relay else (rtsp_port, PWA_PATH)
        whip_endpoint = relay.endpoint if relay else whip_endpoint
        self.destination = (whip_endpoint if source == "pwa" else f"rtmp://{host}:{port}/{APP}/{STREAM}")
        self.ffmpeg = ffmpeg
        self.store = Store(folder)
        self.started = time.monotonic()
        self.deadline = self.started + duration_s
        self.lock = threading.Condition()
        self.state = "listening"
        self.events: deque = deque(maxlen=10)
        self.error: str | None = None
        self.diagnostics: deque[str] = deque(maxlen=40)
        self.newest = None
        self.newest_at = 0.0
        self.through_tunnel = False   # frames come from the relay's gateway, not from FFmpeg
        self.connection = 0           # a new publisher connection starts a new one
        self.frames = 0
        self.connected_at = 0.0       # the first frame of this connection, and how many came since
        self.received = 0
        self.rate: deque[float] = deque(maxlen=25)
        self.burst: list | None = None
        self.candidate: dict | None = None
        self.guide = None             # board_guide.Guide leading the operator, when one does
        self.proc: subprocess.Popen | None = None
        self.stopping = False
        self.listen_since = 0.0
        self.supervisor = threading.Thread(target=self._supervise, name=f"board-scan-{self.id}", daemon=True)

    # decoder ---------------------------------------------------------------
    def _command(self) -> list[str]:
        url = f"rtmp://{'[' + self.address + ']' if ':' in self.address else self.address}:{self.port}/{APP}/{STREAM}"
        long_side, short_side = MAX_LONG, MAX_SHORT
        box = (f"scale=w='min(iw,if(gt(iw,ih),{long_side},{short_side}))'"
               f":h='min(ih,if(gt(iw,ih),{short_side},{long_side}))':force_original_aspect_ratio=decrease")
        inputs = (["-rtsp_transport", "tcp", "-timeout", str(int(STALE_S * 1_000_000)),
                   "-i", f"rtsp://127.0.0.1:{self.rtsp_port}/{self.rtsp_path}"]
                  if self.source == "pwa" else
                  ["-listen", "1", "-timeout", str(FIRST_FRAME_S), "-i", url])
        return [self.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "warning",
                *inputs,
                "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", f"fps={SAMPLE_HZ},{box}",
                "-f", "image2pipe", "-c:v", "bmp", "-pix_fmt", "bgr24", "pipe:1"]

    def _launch(self) -> None:
        with self.lock:
            if self.stopping:
                return
            try:
                self._launch_locked()
            except OSError as exc:
                self.state, self.error = "error", f"Could not launch FFmpeg: {exc}"
                self.lock.notify_all()

    def _launch_locked(self) -> None:
        self.proc = subprocess.Popen(self._command(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, bufsize=0,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.listen_since = time.monotonic()
        proc = self.proc
        threading.Thread(target=self._drain, args=(proc,), daemon=True).start()
        threading.Thread(target=self._read, args=(proc,), daemon=True).start()

    def _drain(self, proc) -> None:
        for raw in iter(proc.stderr.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if line:
                with self.lock:
                    self.diagnostics.append(line[:300])

    def _read(self, proc) -> None:
        connected = False
        try:
            for img in read_bmp_frames(proc.stdout):
                with self.lock:
                    if proc is not self.proc:
                        return
                    self._take(img, new=not connected, through_tunnel=False)
                    connected = True
        except ValueError as exc:
            with self.lock:
                self.error = str(exc)

    def _take(self, img, new: bool, through_tunnel: bool) -> None:
        """A frame arrived; `new` when it is the first of its connection. Called with the lock held."""
        now = time.monotonic()
        if new:
            self.connection += 1
            self.connected_at, self.received = now, 0
            self.rate.clear()
            self._tell("The phone's picture is arriving." if self.connection == 1 else "The stream is back.")
            self.state, self.error = "streaming", None
        self.through_tunnel = through_tunnel
        self.newest, self.newest_at = img, now
        self.frames += 1
        self.received += 1
        self.rate.append(now)
        if self.burst is not None and self.burst[0] == self.connection:
            self.burst[1].append(img)
        self.lock.notify_all()

    def take_jpeg(self, data: bytes) -> bool:
        """A frame PWA Camera sent through the tunnel. False if it is not a picture."""
        cv2, np = _cv()
        img = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_COLOR) if data else None
        if img is None:
            return False
        with self.lock:
            if not self.stopping and self.state in ("listening", "stale", "streaming"):
                self._take(img, new=self.state != "streaming" or not self.through_tunnel, through_tunnel=True)
        return True

    def _supervise(self) -> None:
        try:
            self._watch()
        finally:
            if self.relay:
                self.relay.stop()

    def _watch(self) -> None:
        self._launch()
        while True:
            time.sleep(0.25)
            with self.lock:
                if self.stopping or self.state == "error":
                    return
                now = time.monotonic()
                if now >= self.deadline:
                    self.error = "The session reached its duration and was stopped."
                    self._tell("The camera session reached its time limit and is closed: stop streaming.")
                    break
                if self.relay and (failure := self.relay.failure()):
                    self.error = f"The way in for PWA Camera closed ({failure}). Start another scan."
                    self._tell("The phone's connection to this computer closed: start another scan.")
                    break
                if self.state == "streaming" and self.through_tunnel and now - self.newest_at <= STALE_S:
                    continue   # FFmpeg has nothing to read meanwhile
                exited = self.proc is not None and self.proc.poll() is not None
                if self.state == "streaming" and (now - self.newest_at > STALE_S or exited):
                    self._go_stale("The stream stopped: no frame for "
                                   f"{STALE_S:.0f} s." if not exited else "The publisher disconnected.")
                    exited = True
                elif self.state in ("listening", "stale") and exited:
                    self.error = self._listen_failure()
                if not exited:
                    continue
                if self.source == "rtmp" and _bind_error(self.diagnostics):
                    self.state = "error"
                    self.error = f"Port {self.port} on {self.address} is in use by another program."
                    break
                self._reap()
            if self.source == "pwa":
                time.sleep(1.0)  # a relay without a publisher can reject immediately
            self._launch()  # reconnect to the relay or listen for a new RTMP publisher
        with self.lock:
            self._reap()
            self.state = "stopped"

    def _listen_failure(self) -> str:
        tail = " ".join(self.diagnostics)
        if self.relay:
            return ("Waiting for PWA Camera: open the QR code's link on the phone and confirm. On another "
                    "network the picture takes some ten seconds to find its way through the tunnel.")
        if self.source == "pwa":
            return (f"Waiting for PWA Camera at {self.destination}; check MediaMTX, trusted HTTPS, "
                    f"ICE connectivity and the local RTSP port {self.rtsp_port}. Decoder: " + tail[-300:])
        if "codec" in tail.lower() or "decoder" in tail.lower():
            return ("The publisher's video codec is not supported. Choose H.264 in the streaming app. "
                    "Decoder said: " + tail[-300:])
        return (f"No publisher connected within {FIRST_FRAME_S} s; listening again. Check the phone streams "
                f"to {self.destination}, both devices are on the same network, and inbound TCP {self.port} "
                "is allowed. A timeout alone does not prove a firewall block.")

    def _go_stale(self, why: str) -> None:
        self.state, self.error = "stale", why + f" Publish to {self.destination} again."
        self._tell(f"{why} Start it again on the phone, to {self.destination}.")
        self.newest = None
        self.candidate = None   # its frames came from a connection that is gone
        if self.burst is not None:
            self.burst[1].clear()
        self.lock.notify_all()

    def _tell(self, message: str) -> None:
        """Say it to the person holding the phone, and keep it for the next status."""
        self.events.append({"at": datetime.now().isoformat(timespec="seconds"), "message": message})
        threading.Thread(target=notify.tell, args=("KiCad MCP: board camera", message), daemon=True).start()

    def _reap(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for pipe in (proc.stdout, proc.stderr):
            try:
                pipe.close()
            except OSError:
                pass

    # operations ------------------------------------------------------------
    def status(self) -> dict:
        now = time.monotonic()
        with self.lock:
            out = {"session_id": self.id, "state": self.state, "destination": self.destination, "source": self.source,
                   "through_tunnel": self.state == "streaming" and self.through_tunnel,
                   "folder": str(self.folder), "expires_in_s": max(0, round(self.deadline - now)),
                   "frames_decoded": self.frames, "last_error": self.error, "events": list(self.events),
                   "accepted": {f: r["file"] for f, r in self.store.active().items()}}
            if self.newest is not None:
                h, w = self.newest.shape[:2]
                out["dimensions"] = [int(w), int(h)]
                out["frame_age_s"] = round(now - self.newest_at, 2)
            if self.received:
                out["dropped_frames"] = dropped(self.connected_at, self.newest_at, self.received)
            if len(self.rate) > 1:
                span = self.rate[-1] - self.rate[0]
                out["sample_rate_hz"] = round((len(self.rate) - 1) / span, 2) if span > 0 else None
            if self.diagnostics:
                out["decoder_log"] = list(self.diagnostics)[-5:]
            if self.guide:
                g = self.guide.state()
                out["guide"] = {k: g[k] for k in ("face", "step", "say", "target", "done", "skipped", "total")}
            return out

    def preview(self):
        with self.lock:
            img = self.newest
        return _jpeg(img) if img is not None else None

    def _sweep(self, seconds: float):
        """One picture from a frame a second while the operator moves the lamp round the board."""
        from .board_light import fuse  # noqa: PLC0415
        cv2, _ = _cv()
        kept, last, end = [], 0.0, time.monotonic() + seconds
        with self.lock:
            connection = self.connection
            while (left := end - time.monotonic()) > 0:
                self.lock.wait(min(left, 1.0))
                if self.state != "streaming" or connection != self.connection:
                    raise ToolInputError("The stream was interrupted during the sweep; nothing was captured.",
                                         remedy=f"Publish to {self.destination} again and capture again.")
                if self.newest_at - last >= 1.0:
                    last = self.newest_at
                    kept.append(self.newest)
        # 4K frames take 25 MB each: packed, a whole sweep fits
        scores = [sharpness(f) for f in kept]
        packed = [cv2.imencode(".jpg", f, [cv2.IMWRITE_JPEG_QUALITY, 97])[1] for f in kept]
        del kept
        if len(packed) < SLOW_BURST:
            raise ToolInputError(f"Only {len(packed)} frames arrived in {seconds:.0f} s.",
                                 remedy="Check the network, or lower the phone's resolution or bitrate.")
        fuser, _, _ = fuse(scores, lambda i: cv2.imdecode(packed[i], cv2.IMREAD_COLOR))
        if fuser is None or fuser.used < SLOW_BURST:
            raise ToolInputError("The frames of the sweep do not show the board from the same place.",
                                 remedy="Keep the phone and the board still and move only the lamp, or capture "
                                        "without light_sweep_s.")
        return fuser.picture(), connection, {"frames": len(packed), "combined": fuser.used}

    def capture(self, face: str, light_sweep_s: float | None = None) -> tuple[dict, bytes]:
        if face not in FACES:
            raise ToolInputError(f"face must be front or back, not {face!r}.")
        with self.lock:
            if self.state != "streaming":
                raise ToolInputError(f"Nothing to capture: the session is {self.state}.",
                                     remedy=self.error or f"Start streaming to {self.destination}.")
            if self.burst is not None:
                raise ToolInputError("A capture is already running in this session.",
                                     remedy="Wait for it to finish, then capture again.")
            if light_sweep_s is None:
                self.burst = (self.connection, [])
        if light_sweep_s is not None:
            if isinstance(light_sweep_s, bool) or not SWEEP_S[0] <= light_sweep_s <= SWEEP_S[1]:
                raise ToolInputError(f"light_sweep_s must be from {SWEEP_S[0]} to {SWEEP_S[1]} seconds.")
            img, connection, swept = self._sweep(float(light_sweep_s))
            return self._offer(face, [img], 0, [sharpness(img)], connection, {"light_sweep": swept})
        with self.lock:
            began = time.monotonic()
            try:
                while len(self.burst[1]) < BURST and self.state == "streaming":
                    now = time.monotonic()
                    left = began + SLOW_TIMEOUT_S - now
                    if left <= 0 or now - began >= BURST_TIMEOUT_S and len(self.burst[1]) >= SLOW_BURST:
                        break
                    if now - began < BURST_TIMEOUT_S:
                        left = began + BURST_TIMEOUT_S - now
                    self.lock.wait(left)
                frames, connection = list(self.burst[1]), self.burst[0]
                if self.state != "streaming" or connection != self.connection:
                    raise ToolInputError("The stream was interrupted during the burst; nothing was captured.",
                                         remedy=f"Publish to {self.destination} again and capture again.")
            finally:
                self.burst = None
        if len(frames) < SLOW_BURST:
            raise ToolInputError(f"Only {len(frames)} of {BURST} frames arrived in {SLOW_TIMEOUT_S:.0f} s.",
                                 remedy="Check the network and the phone's bitrate, or lower the resolution.")
        best, scores = rank(frames)
        return self._offer(face, frames, best, scores, connection, {})

    def _offer(self, face: str, frames: list, best: int, scores: list[float], connection: int,
               extra: dict) -> tuple[dict, bytes]:
        """Keep the best frame as the candidate to review."""
        img = frames[best]
        notes = warnings(frames, scores)
        jpeg, size = _jpeg(img)
        candidate = {"candidate_id": uuid.uuid4().hex[:12], "face": face, "image": img,
                     "score": scores[best], "warnings": notes, "connection": connection}
        with self.lock:
            if connection != self.connection or self.state != "streaming":
                raise ToolInputError("The stream was interrupted during the burst; nothing was captured.",
                                     remedy=f"Publish to {self.destination} again and capture again.")
            self.candidate = candidate  # an earlier candidate is no longer valid
        h, w = img.shape[:2]
        return ({"candidate_id": candidate["candidate_id"], "face": face, "score": round(scores[best], 2),
                 "scores": [round(s, 2) for s in scores], "dimensions": [int(w), int(h)], "warnings": notes,
                 "preview_size": list(size), **extra,
                 "next": "Look at the preview, then review_board_face with accept true or false. A score only "
                         "ranks this burst: check that the markings are readable."}, jpeg)

    def review(self, candidate_id: str, accept: bool, scale_points=None, length_mm=None,
               landmarks=None) -> dict:
        with self.lock:
            c = self.candidate
            if c is None or c["candidate_id"] != candidate_id:
                raise ToolInputError("No such candidate: it was reviewed already, replaced by a newer capture, "
                                     "or lost when the stream stopped.",
                                     remedy="Capture the face again with capture_board_face.")
            img = c["image"]
            mm_per_px = measured = marks = None
            if accept:  # a wrong value raises here, while the candidate can still be reviewed again
                size = (img.shape[1], img.shape[0])
                if (scale_points is None) != (length_mm is None):
                    raise ToolInputError("Give both scale_points and length_mm, or neither.")
                if scale_points is not None:
                    mm_per_px = scale(scale_points, length_mm, size)
                    measured = {"points": [[float(p[0]), float(p[1])] for p in scale_points],
                                "length_mm": float(length_mm)}
                if landmarks is not None:
                    marks = _landmarks(landmarks, size)
            self.candidate = None
        if not accept:
            return {"discarded": candidate_id, "face": c["face"]}
        try:
            row = self.store.accept(c["face"], img, c["score"], c["warnings"], mm_per_px,
                                    scale=measured, landmarks=marks)
        except OSError as exc:
            with self.lock:
                # Keep it: the operator may free space and accept again.
                if self.candidate is None and self.state == "streaming" and self.connection == c["connection"]:
                    self.candidate = c
            raise ToolInputError(f"The picture could not be saved: {exc}. Earlier pictures are untouched.",
                                 remedy="Free disk space or fix the folder's permissions, then review again.") from exc
        return {**row, "path": str(self.folder / row["file"]),
                "calibration": "scaled" if mm_per_px else "missing: pass scale_points and length_mm on a retake"}

    # the guide -------------------------------------------------------------
    def start_guide(self, face: str, columns: int | None = None, rows: int | None = None,
                    source: str | None = None, corners=None, tiles: list[int] | None = None) -> None:
        """Lead the operator over `face`. Nothing given, a guide of this face already running goes on."""
        from . import board_guide  # noqa: PLC0415
        if face not in FACES:
            raise ToolInputError(f"face must be front or back, not {face!r}.")
        if self.stopping or self.state == "error":
            raise ToolInputError("This scan is over.", remedy="Start one with start_board_scan.")
        old = self.guide if self.guide and self.guide.face == face else None
        if old and columns is None and rows is None and source is None and corners is None and tiles is None:
            return
        if old:  # the same grid on the same picture, unless said otherwise
            columns, rows = columns or old.columns or None, rows or old.rows or None
        reference = self._reference(face, source, corners, old)
        store = self.store
        guide = board_guide.Guide(
            face, lambda img: store.accept(face, img, sharpness(img), [], None)["file"],
            lambda img, info: store.guided(face, img, info), reference, columns, rows, tiles)
        with self.lock:
            self.guide = guide
            self._tell("Move the phone over the board, close up" +
                       (": follow the guide on its screen." if self.relay else "."))
            self.lock.notify_all()
        threading.Thread(target=self._lead, args=(guide,), name=f"board-guide-{self.id}", daemon=True).start()

    def _reference(self, face: str, source: str | None, corners, old):
        """The picture of the whole face the phone is found on; None when the guide has to take it."""
        from . import board_guide, board_photos  # noqa: PLC0415
        cv2, np = _cv()

        def read(path: Path):
            try:
                data = np.fromfile(path, np.uint8)
            except OSError:
                data = None
            img = cv2.imdecode(data, cv2.IMREAD_COLOR) if data is not None and data.size else None
            if img is None:
                raise ToolInputError(f"{path} is not a picture that can be read.")
            return img

        if source is None and corners is None and old and old.reference:
            return old.reference
        accepted = [r["file"] for r in self.store.data["faces"][face]]
        if source is None and corners is not None and not accepted:
            raise ToolInputError("corners need a picture: pass source, or accept one of the whole face first.")
        if source is not None:
            tries = [(Path(source).expanduser().resolve(), str(Path(source).expanduser().resolve()))]
        else:  # the newest accepted picture that shows the whole board, not a close-up
            tries = [(self.folder / name, name) for name in reversed(accepted)]
        for path, name in tries:
            img = read(path)
            quad = board_photos._points(corners, 4, "corners") if corners is not None else board_guide.board_quad(img)
            if quad is not None:
                return board_guide.Reference(img, quad, name)
        if source is not None:
            raise ToolInputError(f"The board's corners are not certain in {source}.",
                                 remedy="Pass corners: the board's four corners in that picture's pixels.")
        return None

    def _lead(self, guide) -> None:
        seen = -1
        while True:
            with self.lock:
                if self.stopping or self.guide is not guide or guide.finished:
                    return
                if self.state != "streaming" or self.frames == seen or self.newest is None:
                    self.lock.wait(0.5)
                    continue
                frame, seen = self.newest, self.frames
            try:
                guide.observe(frame, time.monotonic())
            except Exception as exc:  # noqa: BLE001 - one bad frame must not end the guide
                guide.error = f"{type(exc).__name__}: {exc}"
                time.sleep(0.5)

    def phone_guide(self, name: str, body: bytes | None) -> tuple[int, str, bytes]:
        """What PWA Camera asks through the tunnel: the instruction, the map, "shoot" or "skip"."""
        guide = self.guide
        if name == "guide.jpg":
            picture = guide.map_jpeg() if guide else b""
            return (200, "image/jpeg", picture) if picture else (404, "text/plain", b"")
        if body is not None:
            done = guide is not None and guide.ask(body.decode("ascii", "replace").strip())
            return (204 if done else 400), "text/plain", b""
        state = guide.state() if guide else {"active": False}
        return 200, "application/json", json.dumps(state).encode("utf-8")

    def stop(self) -> dict:
        with self.lock:
            if not self.stopping and self.state != "stopped":
                self._tell("The camera session is closed: you can stop streaming.")
            self.stopping = True
            self.candidate = None
            self.lock.notify_all()
            self._reap()
            self.state = "stopped"
        if self.relay:
            self.relay.stop()
        shutil.rmtree(self.folder / ".candidates", ignore_errors=True)
        active = self.store.active()
        missing = [f for f in FACES if f not in active]
        unscaled = [f for f, r in active.items() if not r.get("mm_per_px")]
        out = {"stopped": True, "session_id": self.id, "folder": str(self.folder),
               "manifest": str(self.store.manifest) if self.store.manifest.is_file() else None,
               "accepted": {f: r["file"] for f, r in active.items()}, "missing": missing}
        if not missing:
            back = active["back"].get("landmarks") or {}
            out["shared_landmarks"] = [n for n in active["front"].get("landmarks") or {} if n in back]
        if unscaled:
            out["unscaled"] = unscaled
        if guided := self.store.data.get("guided"):
            out["guided"] = [r["file"] for r in guided]
        return out


def _bind_error(lines) -> bool:
    tail = " ".join(lines).lower()
    return "address already in use" in tail or "cannot assign requested address" in tail or "bind" in tail


_SESSIONS: dict[str, Session] = {}
_REGISTRY = threading.Lock()


def _lan_address() -> str:
    """The address this machine uses on its local network (no packet is sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("192.168.0.1", 9))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


def _check_bind(address: str, port: int) -> None:
    family = socket.AF_INET6 if ":" in address else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as s:
        if os.name != "nt":
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind((address, port))
        except OSError as exc:
            if exc.errno in (98, 48, 10048) or "in use" in str(exc).lower():
                raise ToolInputError(f"Port {port} on {address} is in use by another program.",
                                     remedy="Close that program or pass another port.") from exc
            raise ToolInputError(f"Cannot listen on {address}:{port}: {exc}.",
                                 remedy="Pass an address of this computer's network interface.") from exc


def _check_space(folder: Path) -> None:
    """Refuse a disk without room for the pictures, before the operator sets up the phone."""
    while not folder.exists() and folder != folder.parent:
        folder = folder.parent
    try:
        free = shutil.disk_usage(folder).free
    except OSError as exc:
        raise ToolInputError(f"{folder} cannot be used: {exc}.", remedy="Pass another output_dir.") from exc
    if free < MIN_FREE_BYTES:
        raise ToolInputError(f"Only {free // 2**20} MB free on the disk of {folder}; a scan needs "
                             f"{MIN_FREE_BYTES // 2**20} MB.", remedy="Free space or pass another output_dir.")


def start(output_dir: str, local_address: str | None = None, port: int = 1935, duration_s: float = 1800,
          source: str = "rtmp", whip_endpoint: str | None = None, rtsp_port: int = 8554) -> dict:
    if not access.POLICY.local:
        raise ToolInputError("Board scanning runs in local (stdio) sessions only: the camera receiver takes "
                             "whatever a publisher on the network sends.",
                             remedy="Run the scan from a local MCP client on the computer the phone streams to.")
    if source not in ("rtmp", "pwa"):
        raise ToolInputError("source must be 'rtmp' (AnyCamera) or 'pwa' (WebRTC/WHIP).")
    if source == "pwa":
        if whip_endpoint is None:
            whip_endpoint = os.environ.get("KICAD_MCP_WHIP_ENDPOINT")
        if whip_endpoint is not None:
            whip_endpoint = _pwa_endpoint(whip_endpoint)
        if not (1 <= int(rtsp_port) <= 65535):
            raise ToolInputError("rtsp_port must be a valid TCP port.")
    ffmpeg = find_ffmpeg()
    if not ffmpeg:
        raise ToolInputError("FFmpeg is not installed.", remedy=_INSTALL_REMEDY)
    _cv()
    if not (1 <= int(port) <= 65535):
        raise ToolInputError(f"Port {port} is not a TCP port.")
    if not (10 <= float(duration_s) <= 4 * 3600):
        raise ToolInputError("duration_s must be between 10 s and 4 hours.")
    address = local_address or _lan_address()
    try:
        address = str(ipaddress.ip_address(address.strip("[]")))
    except ValueError as exc:
        raise ToolInputError(f"{local_address!r} is not an IP address.",
                             remedy="Pass this computer's LAN address, e.g. 192.168.1.20.") from exc
    with _REGISTRY:
        for other in _SESSIONS.values():
            if other.state not in ("stopped", "error"):
                raise ToolInputError(f"Session {other.id} is already scanning; one publisher at a time.",
                                     remedy=f"Stop it with stop_board_scan({other.id!r}) first.")
        if source == "rtmp":
            _check_bind(address, int(port))
        base = Path(output_dir).expanduser().resolve()
        _check_space(base)
        folder = base / f"board-scan-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
        n = 1
        while folder.exists():
            n += 1
            folder = base / f"board-scan-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{n}"
        relay = phone_relay.Relay(address) if source == "pwa" and whip_endpoint is None else None
        try:
            folder.mkdir(parents=True)
            session = Session(folder.resolve(), address, int(port), float(duration_s), ffmpeg,
                              source, whip_endpoint, int(rtsp_port), relay)
            if relay:
                relay.receive(session.take_jpeg, session.phone_guide)
        except BaseException:
            if relay:
                relay.stop()
            raise
        _SESSIONS[session.id] = session
    session.supervisor.start()
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:  # a bind failure shows at once; otherwise it is listening
        time.sleep(0.1)
        with session.lock:
            if session.state == "error" or (source == "rtmp" and session.proc is not None and session.proc.poll() is not None
                                            and _bind_error(session.diagnostics)):
                break
    if session.state == "error" and not _bind_error(session.diagnostics):
        error = session.error or "Could not start decoder."
        stop(session.id)
        raise ToolInputError(error, remedy=_INSTALL_REMEDY)
    if source == "rtmp" and (_bind_error(session.diagnostics) or session.state == "error"):
        stop(session.id)
        raise ToolInputError(f"Port {port} on {address} is in use by another program.",
                             remedy="Close that program or pass another port.")
    if source == "pwa":
        qr = session.folder / "pwa-camera-qr.png"
        _write_atomic(qr, qr_png(_pwa_link(session.destination)))
        return {"session_id": session.id, "state": session.state, "source": source,
                "qr_code": str(qr), "qr_code_on_screen": notify.show_picture(qr),
                "tell_the_operator": f"Scan the QR code in {qr} with the phone's own camera, open the link and "
                                     "confirm: streaming starts by itself. Show them the picture.",
                "destination": session.destination, "phone_app_url": PWA_URL,
                "rtsp_url": f"rtsp://127.0.0.1:{session.rtsp_port}/{session.rtsp_path}", "folder": str(session.folder),
                "expires_in_s": round(duration_s), "setup": pwa_guide(session.destination, int(rtsp_port), own_relay=relay is None),
                "next": "Once the phone has opened the link, call board_scan_status until streaming; then "
                        "capture_board_face of the whole face, review_board_face, and guide_board_face for close-ups. "
                        "If the phone disconnects, the operator opens the same link again: the scan stays alive. "
                        "Stop the PWA publisher separately when finished."}
    return {"session_id": session.id, "state": session.state, "destination": session.destination, "source": source,
            "app": APP, "stream_name": STREAM, "folder": str(session.folder),
            "expires_in_s": round(duration_s),
            "setup": guide(session.destination, session.port),
            "next": (f"Show the setup to the operator, have the phone stream to {session.destination}, then call "
                     "board_scan_status until state is streaming, and capture_board_face. RTMP is "
                     "unencrypted: use a trusted private network.")}


def _session(session_id: str) -> Session:
    s = _SESSIONS.get(session_id)
    if s is None:
        raise ToolInputError(f"No board scan session {session_id!r}.",
                             remedy="Start one with start_board_scan.")
    return s


def status(session_id: str):
    return _session(session_id).status()


def preview(session_id: str):
    return _session(session_id).preview()


def capture(session_id: str, face: str):
    out, _ = _session(session_id).capture(face)
    return out


def capture_with_preview(session_id: str, face: str, light_sweep_s: float | None = None):
    return _session(session_id).capture(face, light_sweep_s)


def review(session_id: str, candidate_id: str, accept: bool, scale_points=None, length_mm=None,
           landmarks=None) -> dict:
    return _session(session_id).review(candidate_id, accept, scale_points, length_mm, landmarks)


def start_guide(session_id: str, face: str, columns: int | None = None, rows: int | None = None,
                source: str | None = None, corners=None, tiles: list[int] | None = None) -> None:
    _session(session_id).start_guide(face, columns, rows, source, corners, tiles)


def guide_state(session_id: str) -> dict:
    """Where the guide is, without building the whole report."""
    s = _session(session_id)
    out = s.guide.state() if s.guide else {"active": False}
    return {**out, "stream": s.state}


def _contact_sheet(files: list[Path], columns: int = 8) -> bytes:
    """Every close-up on one picture, named, to read them in one go."""
    cv2, np = _cv()
    thumbs = []
    for path in files[-48:]:
        img = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_REDUCED_COLOR_2)
        f = 320 / max(img.shape[:2])
        thumbs.append((path.stem, cv2.resize(img, None, fx=f, fy=f, interpolation=cv2.INTER_AREA)))
    height, width = (max(t.shape[axis] for _, t in thumbs) for axis in (0, 1))
    cells = []
    for name, img in thumbs:
        cell = np.zeros((height + 4, width + 4, 3), np.uint8)
        cell[:img.shape[0], :img.shape[1]] = img
        for colour, thick in (((0, 0, 0), 5), ((255, 255, 255), 1)):
            cv2.putText(cell, name, (6, height - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.6, colour, thick)
        cells.append(cell)
    cells += [np.zeros_like(cells[0])] * (-len(cells) % columns if len(cells) > columns else 0)
    rows = [np.hstack(cells[i:i + columns]) for i in range(0, len(cells), columns)]
    return cv2.imencode(".jpg", np.vstack(rows), [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()


def guide_report(session_id: str) -> tuple[dict, list[bytes]]:
    """The close-ups taken and what is left, with the board's map when there is one."""
    s = _session(session_id)
    guide = s.guide
    if guide is None:
        raise ToolInputError("No guide is running in this scan.", remedy="Start one with guide_board_face.")
    g = guide.state()
    shots = list(guide.shots)
    out = {"session_id": s.id, "face": guide.face, "finished": guide.finished, "stream": s.state,
           "shown_on_phone": s.relay is not None,
           "columns": g["columns"], "rows": g["rows"], "done": g["done"], "skipped": g["skipped"],
           "remaining": guide.remaining(), "phone_shows": g["say"], "target": g["target"],
           "files": [str(s.folder / r["file"]) for r in shots],
           "soft": [r["file"] for r in shots if r["soft"]],
           "unlocated": [r["file"] for r in shots if not r["located"]]}
    if guide.reference:
        out["reference"] = str(s.folder / guide.reference.name)  # an absolute source stays as it is
    if guide.error:
        out["last_error"] = guide.error
    if s.state != "streaming":
        out["next"] = s.error or "The phone is not streaming: open the QR code's link on it."
    elif not guide.finished:
        out["next"] = ("Close-ups are saved as the phone moves; answer the operator, then call guide_board_face "
                       "again with a short wait_s for the rest, or read the ones in files now.")
    else:
        out["next"] = ("The board is covered. Read the close-ups now (the second picture shows them all), or make one "
                       "detailed picture: combine_board_photos(sources=files, output=..., onto=reference, detail=2), "
                       "where tall parts can come out doubled. Squares still unreadable: guide_board_face(tiles=[...]). "
                       "For the other face have the operator turn the board over and call guide_board_face again.")
    pictures = [guide.picture()] if guide.reference else []
    if shots:
        pictures.append(_contact_sheet([s.folder / r["file"] for r in shots]))
    return out, pictures


def stop(session_id: str) -> dict:
    with _REGISTRY:
        s = _SESSIONS.pop(session_id, None)
    if s is None:
        return {"stopped": False, "session_id": session_id, "note": "No such session, or it was stopped already."}
    return s.stop()


@atexit.register
def _stop_all() -> None:
    for sid in list(_SESSIONS):
        try:
            stop(sid)
        except Exception:  # noqa: BLE001 - the server is exiting: release what can be released
            pass
