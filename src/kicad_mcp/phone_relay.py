"""PWA Camera's way to this computer: a MediaMTX relay behind a temporary HTTPS address.

    phone browser -- HTTPS, to agree on the connection --> tunnel -> Gateway -> MediaMTX
    phone browser -- video, WebRTC over the local network ------------------------> MediaMTX
    MediaMTX -- RTSP on the loopback --> the FFmpeg of board_scan

    on another network (mobile data, a company's Wi-Fi), where that video cannot arrive:
    phone browser -- JPEG frames, HTTPS --> tunnel -> Gateway --> board_scan

The tunnel is an SSH port forward to a free service that needs no account (TUNNELS, tried in order). Its
public address carries HTTP and no UDP, so WebRTC's video cannot go through it: frames can.

A browser gives a page its camera, and lets it reach a receiver, over HTTPS only.
The tunnel's address has a certificate every phone accepts, so none is made or
installed. The address and the path in it are random, live as long as the scan,
and reach the phone in a QR code.

MediaMTX comes from its project's GitHub releases, for Windows, macOS and Linux,
checked against the SHA-256 GitHub gives for each file. Found first wins:
KICAD_MCP_MEDIAMTX, the newest `install` unpacked, PATH. ssh is the system's own.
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

REPOS = {"mediamtx": "bluenviron/mediamtx"}
PWA_ORIGIN = "https://lucatib.github.io"
ICE_PORT = 8189
START_S = 45.0
MAX_FRAME = 12 * 1024 * 1024
MAX_SDP = 256 * 1024
TUNNEL_S = 15.0
# service, remote side of the forward, what follows it, the address it answers with
TUNNELS = (
    ("nomatch@srv.us", "1", (), re.compile(r"\b[a-z0-9]{20,}\.srv\.us\b")),
    ("nokey@localhost.run", "80", ("--", "--output", "json"), re.compile(r"\b[a-z0-9]{10,}(?:\.app)?\.lhr\.life\b")),
)
INSTALL_REMEDY = "Call install_phone_relay to download MediaMTX."
SSH_REMEDY = ("Install the OpenSSH client (Windows: Settings > System > Optional features > OpenSSH Client; "
              "Debian: apt install openssh-client).")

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
        arch = "amd64"  # there is no ARM build for Windows, which runs this one
    if arch is None:
        raise ToolInputError(f"There is no {name} download for a {machine} processor.",
                             remedy=f"Install {name} yourself and set KICAD_MCP_{name.upper()} to it.")
    return f"mediamtx_{version}_{system}_{arch}.{'zip' if system == 'windows' else 'tar.gz'}"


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
    """What the tunnel leads to: takes frames at /<path>/frame, answers /<path>/guide, hands /<path>/whip to
    MediaMTX, refuses the rest."""

    def __init__(self, path: str, mediamtx_port: int):
        self.on_frame: Callable[[bytes], bool] | None = None   # False: not a picture
        # ("guide" or "guide.jpg", the body of a POST) -> status, content type, body
        self.on_guide: Callable[[str, bytes | None], tuple[int, str, bytes]] | None = None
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
                asked = self.path.partition("?")[0]
                if self.path == f"/{path}/frame":
                    self._frame()
                elif asked in (f"/{path}/guide", f"/{path}/guide.jpg"):
                    self._guide(asked.rpartition("/")[2])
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

            def _guide(self, name: str) -> None:
                cors = [("Access-Control-Allow-Origin", PWA_ORIGIN), ("Cache-Control", "no-store")]
                if self.command == "OPTIONS":
                    return self._answer(204, [*cors, ("Access-Control-Allow-Methods", "GET, POST"),
                                              ("Access-Control-Allow-Headers", "Content-Type"),
                                              ("Access-Control-Max-Age", "7200")])
                if self.command not in ("GET", "POST"):
                    return self._refuse(405, cors)
                data = self._body(64)
                if data is None:
                    return self._refuse(413, cors)
                if gateway.on_guide is None:
                    return self._answer(503, cors)
                status, kind, body = gateway.on_guide(name, data if self.command == "POST" else None)
                return self._answer(status, [*cors, ("Content-Type", kind)], body)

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

            def handle_error(self, request, client_address):   # a phone that went away
                pass

        self.server = Server(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, name="phone-gateway", daemon=True).start()

    def stop(self) -> None:
        self.on_frame = self.on_guide = None
        self.server.shutdown()
        self.server.server_close()


class _Program:
    def __init__(self, name: str, args: list[str], cwd: Path, address: re.Pattern | None = None):
        self.name, self.lines = name, deque(maxlen=60)
        self.pattern, self.address = address, None
        self.proc = subprocess.Popen([sys.executable, "-c", _GUARD, *args], cwd=cwd, stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            self.lines.append(line[:300])
            if self.pattern and self.address is None and (m := self.pattern.search(line)):
                self.address = f"https://{m[0]}"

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


class Relay:
    """MediaMTX and its tunnel, for one scan."""

    def __init__(self, address: str):
        mediamtx, ssh, keygen = find("mediamtx"), shutil.which("ssh"), shutil.which("ssh-keygen")
        if mediamtx is None:
            raise ToolInputError("MediaMTX is not installed: PWA Camera reaches this computer through it.",
                                 remedy=INSTALL_REMEDY)
        if ssh is None or keygen is None:
            raise ToolInputError("The OpenSSH client is not installed: PWA Camera reaches this computer through it.",
                                 remedy=SSH_REMEDY)
        self.path = f"pcb-{secrets.token_hex(16)}"
        self.rtsp_port, http = _free_port(), _free_port()
        ice = _free_port(socket.SOCK_DGRAM, address, ICE_PORT)
        self.folder = Path(tempfile.mkdtemp(prefix="kicad-mcp-relay-"))
        self.running: list[_Program] = []
        self._stopping = threading.Lock()
        self.gateway: Gateway | None = Gateway(self.path, http)
        try:
            settings = self.folder / "mediamtx.yml"
            settings.write_text(config(self.path, address, http, self.rtsp_port, ice), encoding="utf-8")
            relay = self._run("mediamtx", [mediamtx, str(settings)])
            self._wait(relay, lambda: relay.said("[WebRTC]"), time.monotonic() + START_S)
            address = self._tunnel(ssh, keygen)
        except BaseException:
            self.stop()
            raise
        self.endpoint = f"{address}/{self.path}/whip"

    def receive(self, on_frame: Callable[[bytes], bool], on_guide: Callable | None = None) -> None:
        """Where the frames that come through the tunnel go, and who answers the phone about the guide."""
        self.gateway.on_frame = on_frame
        self.gateway.on_guide = on_guide

    def _run(self, name: str, args: list[str], address: re.Pattern | None = None) -> _Program:
        program = _Program(name, args, self.folder, address)
        self.running.append(program)
        return program

    @staticmethod
    def _wait(program: _Program, ready, deadline: float) -> None:
        while not ready():
            if not program.alive() or time.monotonic() > deadline:
                raise ToolInputError(f"{program.name} did not start: {' '.join(list(program.lines)[-4:])[-600:]}",
                                     remedy="Try again, or scan with camera_source='rtmp'.")
            time.sleep(0.1)

    def _tunnel(self, ssh: str, keygen: str) -> str:
        """The public address of the first service that gives one."""
        key = self.folder / "key"   # of this scan only: srv.us derives the address from it
        subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-C", "scan", "-f", str(key)], check=True,
                       stdin=subprocess.DEVNULL, capture_output=True, timeout=20,
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        hosts = install_root() / "known_hosts"   # kept: a service that changes its key is refused
        hosts.parent.mkdir(parents=True, exist_ok=True)
        settings = self.folder / "ssh_config"   # a file, as ssh on Windows takes no quotes in -o
        settings.write_text(
            f'IdentityFile "{key.as_posix()}"\nUserKnownHostsFile "{hosts.as_posix()}"\n'
            "IdentitiesOnly yes\nIdentityAgent none\nBatchMode yes\nStrictHostKeyChecking accept-new\n"
            "ExitOnForwardFailure yes\nConnectTimeout 10\nServerAliveInterval 15\nServerAliveCountMax 3\n",
            encoding="utf-8")
        failed = []
        for service, remote, extra, address in TUNNELS:
            tunnel = self._run("ssh", [
                ssh, "-T", "-F", str(settings),
                "-R", f"{remote}:127.0.0.1:{self.gateway.port}", service, *extra], address)
            deadline = time.monotonic() + TUNNEL_S
            while tunnel.address is None and tunnel.alive() and time.monotonic() < deadline:
                time.sleep(0.1)
            if tunnel.address and tunnel.alive():
                return tunnel.address
            self.running.remove(tunnel)
            tunnel.stop()
            failed.append(f"{service.partition('@')[2]}: {(' '.join(list(tunnel.lines)[-3:]) or 'no answer')[-200:]}")
        raise ToolInputError(f"No tunnel for the phone could be opened. {'; '.join(failed)}",
                             remedy="Check this computer is on the internet and its network lets SSH out (TCP 22), or "
                                    "scan with camera_source='rtmp' on the same network.")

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
