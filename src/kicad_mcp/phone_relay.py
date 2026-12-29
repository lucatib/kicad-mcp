"""PWA Camera's way to this computer: a MediaMTX relay behind a temporary HTTPS address.

    phone browser -- HTTPS, to agree on the connection --> Cloudflare quick tunnel -> Gateway -> MediaMTX
    phone browser -- video, WebRTC over the local network ------------------------> MediaMTX
    MediaMTX -- RTSP on the loopback --> the FFmpeg of board_scan

    on another network (mobile data, a company's Wi-Fi), where that video cannot arrive:
    phone browser -- JPEG frames, HTTPS --> Cloudflare quick tunnel -> Gateway --> board_scan

A tunnel's public address carries HTTP and no UDP, so WebRTC's video cannot go through it: frames can.

With KICAD_MCP_TUNNEL_HOST and KICAD_MCP_TUNNEL_TOKEN the tunnel is the user's own, on their domain, in
place of a quick one. The path in it is still random for each scan.

A browser gives a page its camera, and lets it reach a receiver, over HTTPS only.
The tunnel's address has a certificate every phone accepts, so none is made or
installed. The address and the path in it are random, live as long as the scan,
and reach the phone in a QR code.

Both programs come from their projects' GitHub releases, for Windows, macOS and
Linux, checked against the SHA-256 GitHub gives for each file. Found first wins:
KICAD_MCP_MEDIAMTX or KICAD_MCP_CLOUDFLARED, the newest `install` unpacked, PATH.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import platform
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
from collections import deque
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .errors import ToolInputError
from .freerouting import _version_key

REPOS = {"mediamtx": "bluenviron/mediamtx", "cloudflared": "cloudflare/cloudflared"}
PWA_ORIGIN = "https://lucatib.github.io"
ICE_PORT = 8189
START_S = 45.0
TUNNEL_PORT = 8188   # where a tunnel of the user's own leads: its settings name the port
MAX_FRAME = 12 * 1024 * 1024
MAX_SDP = 256 * 1024
INSTALL_REMEDY = "Call install_phone_relay to download MediaMTX and cloudflared."
_ADDRESS = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

# Runs a program for as long as this process holds the guard's stdin: when the server ends,
# however it ends, the pipe closes and the public address goes with it.
_GUARD = """
import os, subprocess, sys, threading
p = subprocess.Popen(sys.argv[1:], stdin=subprocess.DEVNULL, stdout=sys.stdout, stderr=subprocess.STDOUT,
                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
def watch():
    sys.stdin.buffer.read()
    p.terminate()
    try:
        p.wait(5)
    except subprocess.TimeoutExpired:
        p.kill()
threading.Thread(target=watch, daemon=True).start()
os._exit(p.wait())  # sys.exit would crash on the stdin the thread still reads, over the program's own last words
"""


# --- finding and installing ----------------------------------------------------------


def install_root() -> Path:
    if env := os.environ.get("KICAD_MCP_PHONE_RELAY_HOME"):
        return Path(env)
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share")
    return base / "kicad-mcp" / "phone-relay"


def _exe(name: str) -> str:
    return f"{name}.exe" if sys.platform == "win32" else name


def find(name: str) -> str | None:
    """The program that would run, or None."""
    variable = f"KICAD_MCP_{name.upper()}"
    if env := os.environ.get(variable):
        if not Path(env).is_file():
            raise ToolInputError(f"{variable} points to {env}, which is not a file.", remedy=INSTALL_REMEDY)
        return env
    root = install_root() / name
    if root.is_dir():
        for folder in sorted(root.iterdir(), key=lambda d: _version_key(d.name), reverse=True):
            if (folder / _exe(name)).is_file():
                return str(folder / _exe(name))
    return shutil.which(name)


def _asset(name: str, version: str) -> str:
    machine = platform.machine().lower()
    arch = {"arm64": "arm64", "aarch64": "arm64", "amd64": "amd64", "x86_64": "amd64"}.get(machine)
    system = {"win32": "windows", "darwin": "darwin"}.get(sys.platform, "linux")
    if system == "windows":
        arch = "amd64"  # neither has an ARM build for Windows, which runs this one
    if arch is None:
        raise ToolInputError(f"There is no {name} download for a {machine} processor.",
                             remedy=f"Install {name} yourself and set KICAD_MCP_{name.upper()} to it.")
    if name == "mediamtx":
        return f"mediamtx_{version}_{system}_{arch}.{'zip' if system == 'windows' else 'tar.gz'}"
    return f"cloudflared-{system}-{arch}" + {"windows": ".exe", "darwin": ".tgz"}.get(system, "")


def _open(url: str, timeout: float, accept: str = "*/*"):
    request = urllib.request.Request(url, headers={"User-Agent": "kicad-mcp", "Accept": accept})
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - fixed https URLs


def _member(archive: Path, name: str) -> bytes:
    """The program out of its archive; nothing else is unpacked."""
    if archive.name.endswith(".zip"):
        with zipfile.ZipFile(archive) as z:
            return z.read(name)
    with tarfile.open(archive) as t:
        for member in t:
            if member.isfile() and Path(member.name).name == name:
                return t.extractfile(member).read()
    raise ToolInputError(f"{archive.name} holds no {name}.", remedy="Try again later.")


def _install(name: str, force: bool, timeout: float) -> dict:
    with _open(f"https://api.github.com/repos/{REPOS[name]}/releases/latest", 20,
               "application/vnd.github+json") as r:
        release = json.load(r)
    version = release["tag_name"]
    target = install_root() / name / version.lstrip("v") / _exe(name)
    if target.is_file() and not force:
        return {"version": version, "path": str(target), "installed": False}
    wanted = _asset(name, version)
    asset = next((a for a in release["assets"] if a["name"] == wanted), None)
    digest = (asset or {}).get("digest") or ""
    if not digest.startswith("sha256:"):
        raise ToolInputError(f"{REPOS[name]} {version} has no {wanted} with a SHA-256.",
                             remedy=f"Install {name} yourself and set KICAD_MCP_{name.upper()} to it.")
    with tempfile.TemporaryDirectory() as tmp:
        got = Path(tmp) / wanted
        with _open(asset["browser_download_url"], timeout) as r, got.open("wb") as f:
            shutil.copyfileobj(r, f)
        if hashlib.sha256(got.read_bytes()).hexdigest() != digest[7:].lower():
            raise ToolInputError(f"{wanted} does not match its published SHA-256.", remedy="Try again.")
        packed = wanted.endswith((".zip", ".tgz", ".tar.gz"))
        data = _member(got, _exe(name)) if packed else got.read_bytes()
    target.parent.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(".part")
    part.write_bytes(data)
    part.chmod(0o755)
    part.replace(target)
    return {"version": version, "path": str(target), "installed": True, "sha256": digest[7:]}


def install(force: bool = False, timeout: float = 300.0) -> dict:
    return {name: _install(name, force, timeout) for name in REPOS}


# --- running -------------------------------------------------------------------------


def _free_port(kind=socket.SOCK_STREAM, address: str = "127.0.0.1", preferred: int = 0) -> int:
    for port in (preferred, 0):
        with socket.socket(socket.AF_INET, kind) as s:
            try:
                s.bind((address, port))
                return s.getsockname()[1]
            except OSError:
                if port == 0:
                    raise
    raise AssertionError


def config(path: str, address: str, http: int, rtsp: int, ice: int) -> str:
    """MediaMTX's settings: HTTP and RTSP on the loopback, video on the local network, one secret path."""
    return json.dumps({  # JSON is YAML
        "logLevel": "info", "rtmp": False, "hls": False, "srt": False, "moq": False,
        "rtsp": True, "rtspAddress": f"127.0.0.1:{rtsp}", "rtspTransports": ["tcp"],
        "webrtc": True, "webrtcAddress": f"127.0.0.1:{http}", "webrtcEncryption": False,
        "webrtcAllowOrigins": [PWA_ORIGIN], "webrtcLocalUDPAddress": f"{address}:{ice}",
        "webrtcIPsFromInterfaces": False, "webrtcAdditionalHosts": [address],
        "authMethod": "internal",
        "authInternalUsers": [{"user": "any", "ips": ["127.0.0.1"], "permissions": [
            {"action": "publish", "path": path}, {"action": "read", "path": path}]}],
        "paths": {path: {"source": "publisher", "overridePublisher": True}},
    }, indent=1)


class Gateway:
    """What the tunnel leads to: takes frames at /<path>/frame, hands /<path>/whip to MediaMTX, refuses the rest."""

    def __init__(self, path: str, mediamtx_port: int, port: int = 0):
        self.on_frame: Callable[[bytes], bool] | None = None   # False: not a picture
        gateway = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = 30

            def log_message(self, *args):   # stdout belongs to the MCP client
                pass

            def _answer(self, status: int, headers=(), body: bytes = b"") -> None:
                self.send_response(status)
                for name, value in headers:
                    self.send_header(name, value)
                if status != 204:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def _refuse(self, status: int, headers=()) -> None:
                self.close_connection = True   # a body may be left unread
                self._answer(status, headers)

            def _body(self, limit: int) -> bytes | None:
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return None
                if "Transfer-Encoding" in self.headers or not 0 <= size <= limit:
                    return None
                data = self.rfile.read(size)
                return data if len(data) == size else None

            def _handle(self) -> None:
                if self.path == f"/{path}/frame":
                    self._frame()
                elif self.path == f"/{path}/whip" or self.path.startswith(f"/{path}/whip/"):
                    self._whip()
                else:
                    self._refuse(404)

            do_GET = do_POST = do_PATCH = do_DELETE = do_OPTIONS = _handle

            def _frame(self) -> None:
                cors = [("Access-Control-Allow-Origin", PWA_ORIGIN)]
                if self.command == "OPTIONS":
                    return self._answer(204, [*cors, ("Access-Control-Allow-Methods", "POST"),
                                              ("Access-Control-Allow-Headers", "Content-Type"),
                                              ("Access-Control-Max-Age", "7200")])
                if self.command != "POST":
                    return self._refuse(405, cors)
                data = self._body(MAX_FRAME)
                if data is None:
                    return self._refuse(413, cors)
                if gateway.on_frame is None:
                    return self._answer(503, cors)
                return self._answer(204 if gateway.on_frame(data) else 400, cors)

            def _whip(self) -> None:
                data = self._body(MAX_SDP)
                if data is None:
                    return self._refuse(413)
                kept = {k: v for k, v in self.headers.items() if k.lower() in (
                    "origin", "content-type", "if-match", "access-control-request-method",
                    "access-control-request-headers")}
                relay = http.client.HTTPConnection("127.0.0.1", mediamtx_port, timeout=20)
                try:
                    relay.request(self.command, self.path, data or None, kept)
                    answer = relay.getresponse()
                    body = answer.read()
                except (OSError, http.client.HTTPException):
                    return self._answer(502)
                finally:
                    relay.close()
                return self._answer(answer.status, [(k, v) for k, v in answer.getheaders() if k.lower() not in (
                    "content-length", "transfer-encoding", "connection", "date", "server")], body)

        class Server(ThreadingHTTPServer):
            daemon_threads = True
            allow_reuse_address = sys.platform != "win32"   # there it would share a port in use

            def handle_error(self, request, client_address):   # a phone that went away
                pass

        try:
            self.server = Server(("127.0.0.1", port), Handler)
        except OSError as exc:
            raise ToolInputError(f"Port {port} on this computer is in use, and the Cloudflare tunnel leads there.",
                                 remedy="Stop the other scan or program, or change the port in the tunnel's "
                                        "settings and in KICAD_MCP_TUNNEL_PORT.") from exc
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, name="phone-gateway", daemon=True).start()

    def stop(self) -> None:
        self.on_frame = None
        self.server.shutdown()
        self.server.server_close()


class _Program:
    def __init__(self, name: str, args: list[str], cwd: Path, env: dict[str, str] | None = None):
        self.name, self.lines = name, deque(maxlen=60)
        self.address = None
        self.proc = subprocess.Popen([sys.executable, "-c", _GUARD, *args], cwd=cwd, stdin=subprocess.PIPE,
                                     env={**os.environ, **(env or {})},
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            self.lines.append(line[:300])
            if self.address is None and (m := _ADDRESS.search(line)) and "api." not in m[0]:
                self.address = m[0]

    def alive(self) -> bool:
        return self.proc.poll() is None

    def said(self, text: str) -> bool:
        return any(text in line for line in list(self.lines))

    def stop(self) -> None:
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.reader.join(2)
        self.proc.stdout.close()


def _resolves(host: str) -> bool:
    """Is the address in the public DNS yet? Asked over HTTPS, so this network's resolver does not
    learn, and keep telling the phone, that it does not exist."""
    try:
        with _open(f"https://cloudflare-dns.com/dns-query?name={host}&type=A", 5, "application/dns-json") as r:
            return bool(json.load(r).get("Answer"))
    except (OSError, ValueError):
        return False


def own_tunnel() -> tuple[str, str, int] | None:
    """The user's own tunnel (host, token, local port), or None for a quick one."""
    host = os.environ.get("KICAD_MCP_TUNNEL_HOST", "").strip().lower()
    token = os.environ.get("KICAD_MCP_TUNNEL_TOKEN", "").strip()
    if not host and not token:
        return None
    remedy = "See 'Your own Cloudflare tunnel' in docs/undocumented-boards.md, then reconnect this server."
    if not host or not token:
        raise ToolInputError("KICAD_MCP_TUNNEL_HOST and KICAD_MCP_TUNNEL_TOKEN go together: one is missing.",
                             remedy=remedy)
    if not re.fullmatch(r"([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z0-9-]{2,}", host):
        raise ToolInputError("KICAD_MCP_TUNNEL_HOST must be a host name alone, such as pcb.example.com.", remedy=remedy)
    port = os.environ.get("KICAD_MCP_TUNNEL_PORT", "").strip() or str(TUNNEL_PORT)
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise ToolInputError("KICAD_MCP_TUNNEL_PORT must be a TCP port.", remedy=remedy)
    return host, token, int(port)


class Relay:
    """MediaMTX and its tunnel, for one scan."""

    def __init__(self, address: str):
        programs = {name: find(name) for name in REPOS}
        if missing := [name for name, path in programs.items() if path is None]:
            raise ToolInputError(f"{' and '.join(missing)} not installed: PWA Camera reaches this computer "
                                 "through them.", remedy=INSTALL_REMEDY)
        own = own_tunnel()
        self.path = f"pcb-{secrets.token_hex(16)}"
        self.rtsp_port, http = _free_port(), _free_port()
        ice = _free_port(socket.SOCK_DGRAM, address, ICE_PORT)
        self.folder = Path(tempfile.mkdtemp(prefix="kicad-mcp-relay-"))
        self.running: list[_Program] = []
        self._stopping = threading.Lock()
        self.gateway: Gateway | None = Gateway(self.path, http, own[2] if own else 0)
        try:
            settings = self.folder / "mediamtx.yml"
            settings.write_text(config(self.path, address, http, self.rtsp_port, ice), encoding="utf-8")
            none = self.folder / "cloudflared.yml"  # a named tunnel's settings would stop a quick one
            none.write_text("{}\n", encoding="utf-8")
            deadline = time.monotonic() + START_S
            relay = self._run("mediamtx", [programs["mediamtx"], str(settings)])
            self._wait(relay, lambda: relay.said("[WebRTC]"), deadline)
            command = [programs["cloudflared"], "--config", str(none), "tunnel", "--no-autoupdate"]
            if own:  # the token goes in the environment: a command line shows in the process list
                tunnel = self._run("cloudflared", [*command, "run"], {"TUNNEL_TOKEN": own[1]})
                tunnel.address = f"https://{own[0]}"
            else:
                tunnel = self._run("cloudflared", [*command, "--url", f"http://127.0.0.1:{self.gateway.port}"])
            self._wait(tunnel, lambda: tunnel.address and tunnel.said("Registered tunnel connection"), deadline)
            self._wait(tunnel, lambda: _resolves(tunnel.address.removeprefix("https://")), deadline, 1.0,
                       f"The tunnel is open but its address {tunnel.address} is not in the DNS")
        except BaseException:
            self.stop()
            raise
        self.endpoint = f"{tunnel.address}/{self.path}/whip"

    def receive(self, on_frame: Callable[[bytes], bool]) -> None:
        """Where the frames that come through the tunnel go."""
        self.gateway.on_frame = on_frame

    def _run(self, name: str, args: list[str], env: dict[str, str] | None = None) -> _Program:
        program = _Program(name, args, self.folder, env)
        self.running.append(program)
        return program

    @staticmethod
    def _wait(program: _Program, ready, deadline: float, pause: float = 0.1, late: str = "") -> None:
        while not ready():
            if not program.alive() and program.reader.join(2) is None and program.said("status 429"):
                raise ToolInputError("Cloudflare refuses another temporary tunnel for now: too many were asked for (429).",
                                     remedy="Wait some hours before the next scan, or use a tunnel of your own: see "
                                            "'Your own Cloudflare tunnel' in docs/undocumented-boards.md.")
            if late and program.alive() and time.monotonic() > deadline:
                raise ToolInputError(f"{late}.", remedy="Try once more later; many tries in a row make Cloudflare "
                                     "refuse. A tunnel of your own avoids both: see 'Your own Cloudflare tunnel' in "
                                     "docs/undocumented-boards.md.")
            if not program.alive() or time.monotonic() > deadline:
                raise ToolInputError(f"{program.name} did not start: {' '.join(list(program.lines)[-4:])[-600:]}",
                                     remedy="Check this computer is on the internet and try again, or scan with "
                                            "camera_source='rtmp', which needs no internet.")
            time.sleep(pause)

    def failure(self) -> str | None:
        """What stopped running, or None."""
        for program in list(self.running):
            if not program.alive():
                return f"{program.name} stopped: {' '.join(list(program.lines)[-3:])[-400:]}"
        return None

    def stop(self) -> None:
        with self._stopping:
            while self.running:
                self.running.pop().stop()
            if self.gateway:
                self.gateway.stop()
                self.gateway = None
            shutil.rmtree(self.folder, ignore_errors=True)
