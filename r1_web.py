#!/usr/bin/env python3
"""Local management UI for the R1 panel, fan policy, and light.

Serves plain HTTP by default (bound to all interfaces) so it works on any LAN
subnet out of the box. HTTPS is opt-in via --tls for users who terminate TLS
locally instead of behind a reverse proxy.

The web process never writes the framebuffer or PWM registers. Screen and RGB
commands are serialized by the panel process; fan requests go to its separate
controller. No framebuffer image is written to disk or logged.
"""

from __future__ import annotations

import argparse
import base64
from r1_web_ipc import call, CurveConflict, CurveUpdateError
import hashlib
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import ipaddress
import json
import re
import os
from pathlib import Path
import secrets
import ssl
import struct
import subprocess
import threading
import time
from urllib.parse import parse_qs, urlsplit
import zlib

from r1_fan_config import DEFAULT, PROFILES, bundle_digest, config_path, load
from r1_fan_control_ipc import control_status
from r1_panel_runtime import SnapshotCollector, read_state, request
import r1_panel_repository as panel_repo
from r1_panel_repository import HEIGHT, WIDTH, framebuffer_info
from r1_web_views import (render_fans, render_information, valid_rgb_state,
                          information_values, fan_values, render_values)
from r1_web_dom import document_layout, project
from r1_collection import read_snapshot
from r1_svg_painter import paint_svg
from r1_public_frames import PngCache
from r1_theme import load_theme, save_theme
from r1_site_config import SITE
import r1_memory_display as memory_display
import r1_vm_status as vm_monitor


SELECTABLE_THEMES = ("mocha", "latte")
PUBLIC_READONLY = os.environ.get("R1_WEB_PUBLIC", "1").strip().lower() not in ("0", "off", "false", "no")


# Only the HTTP entry point enables IPC. The controller imports local functions.
REMOTE = __name__ == "__main__"
SHARED_DIR = Path("/var/lib/r1-web")
STATE_DIR = Path("/var/lib/r1-web-private")
ADMIN_FILE = STATE_DIR / "admin.json"
INITIAL_FILE = STATE_DIR / "initial-password"
CERT_FILE = STATE_DIR / "server.crt"
KEY_FILE = STATE_DIR / "server.key"
RGB_VERIFIED = SHARED_DIR / "rgb-verified"
VM_MONITOR_LOCK = threading.Lock()
MEMORY_LOCK = threading.Lock()
def _load_allowed() -> tuple:
    """Source networks allowed to reach the web service.

    Defaults to loopback plus all RFC1918 private ranges and CGNAT so the
    panel works on any LAN subnet out of the box, regardless of the host's
    actual IP. Override with the R1_WEB_ALLOWED environment variable
    (comma-separated CIDRs), e.g. "192.168.1.0/24,10.0.0.0/8".
    """
    raw = os.environ.get("R1_WEB_ALLOWED")
    values = [v.strip() for v in raw.split(",") if v.strip()] if raw else (
        "127.0.0.1/32", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10"
    )
    try:
        return tuple(ipaddress.ip_network(v) for v in values)
    except ValueError as error:
        raise RuntimeError(f"invalid R1_WEB_ALLOWED entry: {error}") from error


ALLOWED = _load_allowed()


def _load_trusted_proxies() -> tuple:
    """Forwarding headers are trusted only from explicitly configured peers."""
    values = os.environ.get("R1_WEB_TRUSTED_PROXIES", "").split(",")
    try:
        return tuple(ipaddress.ip_network(value.strip()) for value in values if value.strip())
    except ValueError as error:
        raise RuntimeError(f"invalid R1_WEB_TRUSTED_PROXIES entry: {error}") from error


TRUSTED_PROXIES = _load_trusted_proxies()
# --- Local access log (configurable, privacy-aware) ---
# The web service deliberately avoids logging request bodies, session cookies,
# or framebuffer content. When enabled (the default), it writes a small access
# log with query strings stripped and sensitive endpoints redacted. Disable it
# with R1_WEB_LOG=0 (also accepts off/false/no/disable/disabled).
_LOG_FLAG = os.environ.get("R1_WEB_LOG", "1").strip().lower()
LOG_ENABLED = _LOG_FLAG not in ("0", "off", "false", "no", "disable", "disabled")
WEB_LOG_FILE = STATE_DIR / "access.log"
_WEB_LOG_MAX_BYTES = 1_000_000
_WEB_LOG_BACKUPS = 3
_WEB_LOG_LOCK = threading.Lock()
_SENSITIVE_PREFIXES = ("/api/login", "/api/password", "/api/session")


# Optional per-minute counts. Never use arbitrary paths, query strings or IDs as keys.
WEB_METRICS = os.environ.get("R1_WEB_METRICS") == "1"
_METRIC_LOCK = threading.Lock()
_COUNTERS = {}
_METRIC_START = time.monotonic()
_ROUTES = frozenset(("/api/status", "/api/frame.png", "/api/display-state",
                     "/public/state.json", "/public/layout.json", "/api/rgb",
                     "/api/fan/curves", "/api/vm-monitor", "/api/theme", "/api/memory"))


def web_count(key, amount=1):
    if WEB_METRICS:
        with _METRIC_LOCK:
            _COUNTERS[key] = _COUNTERS.get(key, 0) + amount


def emit_web_metrics():
    global _METRIC_START
    with _METRIC_LOCK:
        now = time.monotonic()
        if now - _METRIC_START < 60:
            return
        payload = dict(event="r1_web_metrics", seconds=round(now - _METRIC_START, 3),
                       counts=_COUNTERS.copy())
        _COUNTERS.clear()
        _METRIC_START = now
    print(json.dumps(payload), flush=True)


def _escape_log_text(value: str) -> str:
    """Keep each event on one line without terminal control characters."""
    return "".join(f"\\x{ord(char):02x}" if ord(char) < 32 or ord(char) == 127 else char
                   for char in str(value))


def _sanitize_access_path(path: str) -> str:
    """Strip userinfo, query and fragment; redact authentication paths."""
    try:
        path = urlsplit(path or "").path
    except ValueError:
        return "<redacted>"
    if any(path.startswith(prefix) for prefix in _SENSITIVE_PREFIXES):
        return "<redacted>"
    return _escape_log_text(path)


def _web_log(format: str, *args) -> None:
    """Append one line to the local access log. Never raises."""
    if not LOG_ENABLED:
        return
    try:
        message = format % args if args else format
    except Exception:
        message = str(format)
    line = time.strftime("%Y-%m-%dT%H:%M:%S%z") + " " + _escape_log_text(message) + "\n"
    try:
        with _WEB_LOG_LOCK:
            if WEB_LOG_FILE.exists() and WEB_LOG_FILE.stat().st_size > _WEB_LOG_MAX_BYTES:
                for i in range(_WEB_LOG_BACKUPS - 1, 0, -1):
                    src = WEB_LOG_FILE.with_suffix(f".log.{i}")
                    dst = WEB_LOG_FILE.with_suffix(f".log.{i + 1}")
                    if src.exists():
                        src.replace(dst)
                WEB_LOG_FILE.replace(WEB_LOG_FILE.with_suffix(".log.1"))
            WEB_LOG_FILE.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
            with os.fdopen(os.open(WEB_LOG_FILE, flags, 0o600), "a", encoding="utf-8") as fh:
                os.fchmod(fh.fileno(), 0o600)
                fh.write(line)
    except OSError:
        pass

HTML = Path(__file__).with_name("r1_web.html")
FAVICON = Path(__file__).with_name("r1_web_favicon.svg")
SESSIONS: dict[str, tuple[float, str]] = {}
FAILURES: dict[str, list[float]] = {}
AUTH_LOCK = threading.Lock()
FRAME_LOCK = threading.Lock()
THEME_LOCK = threading.Lock()
MIRROR_INSTANCE = secrets.token_hex(16)
FRAME_CACHE: tuple[float, tuple[str, str | None], bytes] | None = None
PUBLIC_COLLECTOR: SnapshotCollector | None = None


def hash_password(password: str, salt: bytes | None = None) -> dict:
    if not 8 <= len(password) <= 256:
        raise ValueError("admin password must contain 8–256 characters")
    salt = salt or secrets.token_bytes(16)
    result = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
    return {"salt": salt.hex(), "hash": result.hex()}


def verify_password(password: str, record: dict) -> bool:
    try:
        expected = bytes.fromhex(record["hash"])
        salt = bytes.fromhex(record["salt"])
        result = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=16384, r=8, p=1)
        return hmac.compare_digest(result, expected)
    except (ValueError, KeyError, TypeError):
        return False


def atomic_json(path: Path, record: dict):
    temporary = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(record, stream, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except FileNotFoundError:
            pass


from r1_history import History
HISTORY = History(SHARED_DIR / "history-v1.json", atomic_json)


def memory_settings(record=None):
    """Controller side. Never accept a file path or write the site configuration."""
    with MEMORY_LOCK:
        total = read_snapshot().get("mem_total")
        if type(total) not in (int, float) or not 0 < total <= 10000:
            total = None
        if record is not None:
            if not memory_display.valid(record):
                raise ValueError("invalid memory preference")
            nominal = record["nominal_memory_gib"]
            if nominal is not None and (total is None or nominal < total):
                raise ValueError("unknown or larger system memory")
            atomic_json(memory_display.PREFERENCE, record)
        return {"detected_gib": total, "auto_gib": round(total) if total else None,
                **memory_display.override()}


def vm_monitor_settings():
    snapshot = read_snapshot()
    inventory = snapshot.get("vm_inventory")
    selected, labels = vm_monitor.monitor_config(SITE.vmids)
    return {"available": inventory is not None, "vmids": inventory or [],
            "selected": list(selected), "names": snapshot.get("vm_names", {}), "labels": labels}


def change_admin_password(current: str, new: str) -> None:
    if not isinstance(current, str) or not isinstance(new, str):
        raise ValueError("invalid password request")
    if not 8 <= len(new) <= 256:
        raise ValueError("new password must contain 8–256 characters")
    with AUTH_LOCK:
        record = json.loads(ADMIN_FILE.read_text(encoding="utf-8"))
        if not verify_password(current, record):
            raise ValueError("current password is incorrect")
        if hmac.compare_digest(current, new):
            raise ValueError("new password must differ from current password")
        atomic_json(ADMIN_FILE, hash_password(new))
        SESSIONS.clear()
        try:
            INITIAL_FILE.unlink(missing_ok=True)
        except OSError:
            # The password change is already committed. Do not report it as failed.
            _web_log("operation_error initial_password_cleanup")


def initialize(*, tls=False, tls_name="localhost"):
    STATE_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(STATE_DIR, 0o700)
    theme_file = STATE_DIR / "theme.json"
    if not REMOTE and not theme_file.exists():
        save_theme("mocha", path=theme_file)
    if not ADMIN_FILE.exists():
        password = secrets.token_urlsafe(24)
        atomic_json(ADMIN_FILE, hash_password(password))
        fd = os.open(INITIAL_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(password + "\n")
        print(f"Initial password stored locally at {INITIAL_FILE}; not printed", flush=True)
    if not tls:
        return
    try:
        address = ipaddress.ip_address(tls_name)
        san = f"IP:{address}"
    except ValueError:
        if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?", tls_name):
            raise ValueError("invalid certificate DNS name")
        san = f"DNS:{tls_name}"
    if not CERT_FILE.exists() or not KEY_FILE.exists():
        subprocess.run([
            "openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
            "-sha256", "-nodes", "-days", "365", "-subj", f"/CN={tls_name}",
            "-addext", f"subjectAltName={san}",
            "-keyout", str(KEY_FILE), "-out", str(CERT_FILE),
        ], check=True, capture_output=True, timeout=20)
        os.chmod(KEY_FILE, 0o600)
        os.chmod(CERT_FILE, 0o600)
    print("HTTPS certificate SHA-256 fingerprint:", flush=True)
    subprocess.run(["openssl", "x509", "-in", str(CERT_FILE), "-noout", "-fingerprint", "-sha256"],
                   check=True, timeout=5)


def png_chunk(kind: bytes, payload: bytes) -> bytes:
    body = kind + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body))


def rgb_png(frame: bytes, stride: int) -> bytes:
    if len(frame) < stride * HEIGHT or stride < WIDTH * 4:
        raise ValueError("short framebuffer")
    rows = bytearray((WIDTH * 3 + 1) * HEIGHT)
    for y in range(HEIGHT):
        start = y * stride
        row = frame[start:start + WIDTH * 4]
        offset = y * (WIDTH * 3 + 1) + 1
        rows[offset:offset + WIDTH * 3:3] = row[2::4]
        rows[offset + 1:offset + WIDTH * 3:3] = row[1::4]
        rows[offset + 2:offset + WIDTH * 3:3] = row[0::4]
    header = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, 2, 0, 0, 0)
    return (b"\x89PNG\r\n\x1a\n" + png_chunk(b"IHDR", header)
            + png_chunk(b"IDAT", zlib.compress(rows, 3)) + png_chunk(b"IEND", b""))


def capture_frame(state: str, frame_id: str | None = None) -> bytes:
    global FRAME_CACHE
    key = (state, frame_id)
    with FRAME_LOCK:
        if FRAME_CACHE is not None and FRAME_CACHE[1] == key and time.monotonic() - FRAME_CACHE[0] < 0.7:
            return FRAME_CACHE[2]
        if state == "off":
            raw, stride = bytes(WIDTH * HEIGHT * 4), WIDTH * 4
        else:
            fd = os.open("/dev/fb0", os.O_RDONLY | os.O_CLOEXEC)
            try:
                stride = framebuffer_info(fd)
                raw = os.pread(fd, stride * HEIGHT, 0)
            finally:
                os.close(fd)
        web_count("mirror_encode")
        encoded = rgb_png(raw, stride)
        FRAME_CACHE = (time.monotonic(), key, encoded)
        return encoded


def public_snapshot(*, include_vm_names=False) -> dict:
    """Project only display fields; never expose the raw collector document."""
    if REMOTE:
        return call("display", include_vm_names)
    source = read_snapshot()
    allowed = ('cpu', 'cpu_usage', 'storage_usage',
               'storage_capacity', 'bay_states', 'cpu_model', 'mem_total',
               'mem_used', 'uptime', 'fans', 'captured_at', 'freshness')
    data = {k: source[k] for k in allowed if k in source}
    data.update(memory_display.override())
    data['storage'] = [((str(identity[0]), str(identity[1]), '****'), temp)
                       for identity, temp in source.get('storage', [])]
    data['vms'] = [(name if re.fullmatch(r'VM [0-9]+', str(name)) else 'VM --', status)
                   for name, status in source.get('vms', [])]
    if include_vm_names:
        data['vm_display_names'] = source.get('vm_display_names', {})
    data['clock'] = time.strftime('%H:%M')
    data['control'] = control_status()
    data['rgb'] = None
    data['rgb_state'] = None
    try:
        response = request({'action': 'rgb_state', 'value': None})
        state = valid_rgb_state(response.get('rgb')) if response.get('ok') else None
        if state is not None:
            data['rgb_state'] = state
            data['rgb'] = state[0] != 0
    except (OSError, ValueError, TypeError, KeyError):
        pass
    return data


def collect_public_frames() -> dict:
    """Format public display fields only; compatibility images are requested lazily."""
    data = public_snapshot(include_vm_names=True)
    private_names = data.pop('vm_display_names', {})
    freshness = data.get('freshness')
    if freshness is not None and not freshness.get('valid'):
        raise RuntimeError('shared display unavailable')
    frames = {"values": {"panel": information_values(data), "fans": fan_values(data)},
              "theme": (call("theme") if REMOTE else load_theme())}
    if private_names:
        frames['admin_fans'] = fan_values({**data, 'vm_display_names': private_names})
    frames['groups'] = dict((freshness or {}).get('groups', {}))
    frames['updated'] = time.time()
    return frames


def encode_public_png(svg):
    painter = panel_repo.Painter()
    try:
        paint_svg(painter, svg)
        pixels, stride = painter.pixels()
        return rgb_png(pixels, stride)
    finally:
        painter.close()


PUBLIC_PNG = PngCache(encode_public_png)


PUBLIC_SVG = PngCache(lambda source: render_values(source[0], dict(source[2]), source[1]))


def current_public_frame(*, check_groups=True):
    frames, _ = PUBLIC_COLLECTOR.latest() if PUBLIC_COLLECTOR else ({}, 0)
    if (not 0 <= time.time() - frames.get('updated', 0) <= 45
            or frames.get('freshness', {}).get('valid') is False):
        raise RuntimeError('public display unavailable')
    groups = frames.get('groups')
    if check_groups and groups is not None:
        health = call("health") if REMOTE else read_snapshot().get('freshness', {})
        if not health.get('valid') or health.get('groups', {}) != groups:
            raise RuntimeError('shared display unavailable')
    return frames


PUBLIC_DOCUMENT_LOCK = threading.Lock()
PUBLIC_DOCUMENT_CACHE = None


def projected_pages(frames, spec, *, admin=False):
    """Keep only the latest projection; coalesce clients without caching health."""
    global PUBLIC_DOCUMENT_CACHE
    key = (spec['id'], frames['updated'])
    with PUBLIC_DOCUMENT_LOCK:
        if PUBLIC_DOCUMENT_CACHE is None or PUBLIC_DOCUMENT_CACHE[0] != key:
            pages = {view: project(view, frames['values'][view], frames['theme'])
                     for view in ('panel', 'fans')}
            PUBLIC_DOCUMENT_CACHE = (key, pages)
        pages = PUBLIC_DOCUMENT_CACHE[1]
        if admin and 'admin_fans' in frames:
            return {**pages, 'fans': project('fans', frames['admin_fans'], frames['theme'])}
        return pages


def public_document(include_layout=False, *, admin=False):
    frames = current_public_frame()
    theme = frames['theme']
    spec = document_layout(theme)
    if include_layout:
        return spec
    result = {'id': spec['id'], 'theme': theme,
              'pages': projected_pages(frames, spec, admin=admin),
              'valid_for': max(0, min(30, 45 - (time.time() - frames['updated'])))}
    # Recheck the in-memory worker after projection, without reading the file twice.
    # Every request, including cache hits, has already checked current group health.
    if current_public_frame(check_groups=False).get('updated') != frames['updated']:
        raise RuntimeError('public display changed')
    return result


def public_image(view, svg=False):
    """A compatibility request builds SVG lazily; cache hits never renew health."""
    def current():
        frames = current_public_frame()
        if 'values' in frames:
            source = (view, frames['theme'], tuple(frames['values'][view].items()))
            return PUBLIC_SVG.get(view, source)
        # Accept existing frame providers during rolling upgrades.
        return frames[view + '_svg']

    for _ in range(2):
        source = current()
        result = source if svg else PUBLIC_PNG.get(view, source)
        if current() == source:
            return result
    raise RuntimeError('public display changed during encoding')


def client_allowed(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
        return any(ip in network for network in ALLOWED)
    except ValueError:
        return False


class BoundedHTTPServer(ThreadingHTTPServer):
    """Bound active sockets, including slow TLS handshakes, before creating workers."""
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, *, context=None, max_connections=32):
        self.context = context
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(address, handler)

    def service_actions(self):
        if WEB_METRICS:
            emit_web_metrics()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            if self.context is not None:
                request = self.context.wrap_socket(request, server_side=True)
            super().process_request_thread(request, client_address)
        except (OSError, ValueError):
            self.shutdown_request(request)
            _web_log("operation_error connection")
        finally:
            self._slots.release()

    def handle_error(self, request, client_address):
        # Avoid exception text or request data in the system journal.
        _web_log("operation_error request")


class ProfileCache:
    """Cache only stable, validated disk bundles. Never cache live controller state."""
    def __init__(self):
        self.lock = threading.Lock()
        self.entry = None

    def invalidate(self):
        with self.lock:
            self.entry = None

    @staticmethod
    def signature():
        result = []
        for name in PROFILES:
            path = config_path(name)
            try:
                st = path.stat()
            except FileNotFoundError:
                result.append((path, None))  # Same defaults as fan_config.load.
            else:
                result.append((path, st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns))
        return tuple(result)

    def read(self):
        with self.lock:
            profiles = {}
            try:
                signature = self.signature()
                if self.entry and self.entry[0] == signature:
                    return self.entry[1:]
                self.entry = None
                for name in PROFILES:
                    web_count("profile_load")
                    profiles[name] = load(profile=name)
                if self.signature() != signature:
                    raise ValueError("configuration changed during read")
                self.entry = (signature, profiles, bundle_digest(profiles))
                return self.entry[1:]
            except (OSError, ValueError, KeyError, TypeError, RecursionError):
                self.entry = None
                web_count("profile_error")
                _web_log("operation_error curve_read")
                return dict.fromkeys(PROFILES, DEFAULT), None


PROFILE_CACHE = ProfileCache()


class Handler(BaseHTTPRequestHandler):
    server_version = "R1PanelWeb/1"
    protocol_version = "HTTP/1.1"
    timeout = 15

    def handle_expect_100(self):
        self.send_error(417, "expectation not supported")
        return False

    def parse_request(self):
        if not super().parse_request():
            return False
        lengths = self.headers.get_all("Content-Length", [])
        hosts = self.headers.get_all("Host", [])
        if (len(hosts) != 1 or len(lengths) > 1 or
                self.headers.get_all("Transfer-Encoding", [])):
            self.send_error(400, "invalid request framing")
            return False
        if lengths:
            length = lengths[0]
            if not length.isascii() or not length.isdecimal() or len(length) > 5:
                self.send_error(400, "invalid body length")
                return False
            if int(length) > self._body_limit():
                self.send_error(413, "body too large")
                return False
            if self.command != "POST" and int(length) != 0:
                self.send_error(400, "unexpected request body")
                return False
        return True

    def log_request(self, code="-", size="-"):
        if not LOG_ENABLED:
            return
        path = _sanitize_access_path(getattr(self, "path", ""))
        _web_log("%s %s %s %s", self.address_string(), getattr(self, "command", None) or "-", path, code)

    def log_message(self, format, *args):
        # http.server error strings can contain the entire raw request line.
        # Log only structured, sanitized metadata, never format or its arguments.
        if LOG_ENABLED:
            _web_log("error %s %s", self.address_string(),
                     _sanitize_access_path(getattr(self, "path", "")))

    def _send(self, code: int, body: bytes, mime: str, extra: dict | None = None):
        if WEB_METRICS:
            route = urlsplit(self.path).path
            key = route if route in _ROUTES else "other"
            web_count(key)
            web_count(key + "_bytes", len(body))
            if code >= 400:
                web_count(key + "_errors")
        if code >= 400:
            # Rejected POSTs may have an unread body; never reuse that socket.
            self.close_connection = True
        self.send_response(code)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.send_header("Cache-Control", "no-store, max-age=0")
        self.send_header("Pragma", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; connect-src 'self'")
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code: int, value: dict, extra: dict | None = None):
        self._send(code, json.dumps(value, separators=(",", ":")).encode("utf-8"),
                   "application/json; charset=utf-8", extra)

    def _session(self) -> tuple[str, str] | None:
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie", ""))
            token = jar["r1session"].value
        except (KeyError, cookies.CookieError):
            return None
        with AUTH_LOCK:
            record = SESSIONS.get(token)
            if record is None or record[0] < time.time():
                SESSIONS.pop(token, None)
                return None
            return token, record[1]

    def _trusted_proxy(self) -> bool:
        try:
            peer = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        return any(peer in network for network in TRUSTED_PROXIES)

    def _request_scheme(self) -> str:
        """Scheme of the request as seen by the client.

        Inspects the live socket, and honors X-Forwarded-Proto only from an
        explicitly trusted proxy when the panel
        sits behind a reverse proxy that terminates TLS (the proxy, not this
        process, owns the HTTPS connection).
        """
        if isinstance(self.connection, ssl.SSLSocket):
            return "https"
        proto = ((self.headers.get("X-Forwarded-Proto") or "").lower()
                 if self._trusted_proxy() else "")
        if proto in ("https", "http"):
            return proto
        return "http"

    def _request_host(self) -> str:
        """Host as seen by the client, preferring an upstream-set forwarded host."""
        forwarded = self.headers.get("X-Forwarded-Host") if self._trusted_proxy() else None
        return forwarded or self.headers.get("Host", "")

    def _session_cookie(self, value: str, max_age: int | None = 28800) -> str:
        """Build the session Set-Cookie, only flagging Secure over HTTPS.

        Over plain HTTP a Secure cookie would never be sent by the browser,
        which would silently break login; only set it when the client actually
        reached us over TLS (directly or via a forwarded proto).
        """
        secure = "Secure; " if self._request_scheme() == "https" else ""
        if value == "" or max_age == 0:
            return "r1session=; Max-Age=0; " + secure + "HttpOnly; SameSite=Strict; Path=/"
        return f"r1session={value}; HttpOnly; {secure}SameSite=Strict; Path=/; Max-Age={max_age}"

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin", "")
        return origin == self._request_scheme() + "://" + self._request_host()

    def _allowed(self) -> bool:
        if not client_allowed(self.client_address[0]):
            self._json(403, {"error": "source denied"})
            return False
        if not self._host_ok():
            self._json(403, {"error": "host denied"})
            return False
        return True

    def _host_ok(self) -> bool:
        authority = self._request_host()
        if any(c in authority for c in "\\/@#?\r\n\t "):
            return False
        try:
            parsed = urlsplit("//" + authority)
            host = parsed.hostname
            port = parsed.port
            if not host or port == 0:
                return False
            # Deployment domain policy belongs to the reverse proxy.
            # Keep authority syntax checks without a domain allowlist.
            return True
        except (OSError, ValueError, AttributeError):
            return False

    def _body_limit(self):
        return 16384 if self.command == "POST" and urlsplit(self.path).path == "/api/vm-monitor" else 4096

    def _body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= self._body_limit():
            raise ValueError("invalid body length")
        payload = self.rfile.read(length)
        if len(payload) != length:
            raise ValueError("incomplete body")
        return json.loads(payload.decode("utf-8"))

    def do_GET(self):
        try:
            Handler._get(self)
        except (OSError, ValueError, RuntimeError):
            self._json(503, {"error": "service unavailable"})

    def _get(self):
        if not self._allowed():
            return
        path = urlsplit(self.path).path
        if path == "/":
            self._send(200, HTML.read_bytes(), "text/html; charset=utf-8")
            return
        if path == "/favicon.svg":
            self._send(200, FAVICON.read_bytes(), "image/svg+xml")
            return
        if path == "/api/theme":
            self._json(200, {"theme": (call("theme") if REMOTE else load_theme()), "choices": SELECTABLE_THEMES})
            return
        if path in ("/public/state.json", "/public/layout.json"):
            if not PUBLIC_READONLY and self._session() is None:
                self._json(401, {"error": "login required"})
                return
            try:
                data = public_document(include_layout=path.endswith('layout.json'))
            except (OSError, RuntimeError, ValueError, TypeError, KeyError):
                self._json(503, {"error": "public display unavailable"})
                return
            self._json(200, data)
            return
        if path in ("/public/panel.png", "/public/fans.png",
                    "/public/panel.svg", "/public/fans.svg"):
            if not PUBLIC_READONLY and self._session() is None:
                self._json(401, {"error": "login required"})
                return
            view = "panel" if "/panel." in path else "fans"
            svg = path.endswith(".svg")
            try:
                image = public_image(view, svg=svg)
            except (OSError, RuntimeError, ValueError, TypeError, KeyError):
                self._json(503, {"error": "public display unavailable"})
                return
            self._send(200, image, "image/svg+xml" if svg else "image/png")
            return
        session = self._session()
        if session is None:
            self._json(401, {"error": "login required"})
            return
        if path == "/api/memory":
            settings = call("memory") if REMOTE else memory_settings()
            self._json(200, {"nominal_memory_gib": SITE.nominal_memory_gib, **settings})
            return
        if path == "/api/history":
            cursor = parse_qs(urlsplit(self.path).query).get("after", ["0"])[0]
            if not cursor.isascii() or not cursor.isdecimal() or len(cursor)>10 or int(cursor)%60:
                self._json(400, {"error":"invalid minute"})
                return
            data = call("history", int(cursor)) if REMOTE else HISTORY.get(int(cursor))
            if data is None:
                self._json(503, {"error":"history unavailable"})
                return
            self._json(200, data)
            return
        if path == "/api/status":
            if REMOTE:
                panel, fan, profiles, version, verified = call("status")
            else:
                panel, fan = read_state(), control_status()
                profiles, version = PROFILE_CACHE.read()
                verified = RGB_VERIFIED.exists()
            known = parse_qs(urlsplit(self.path).query).get("curve_id")
            result = {"panel": panel, "fan": fan, "curve_id": version,
                      "curve_error": None if version else "curve configuration unavailable",
                      "rgb_color_enabled": verified, "csrf": session[1]}
            if panel and "frame_id" in panel:
                result["panel"] = dict(panel, mirror_instance=MIRROR_INSTANCE,
                                       valid_ms=max(0, int(1000 * (panel["updated"] + 5 - time.time()))))
            if not version or known != [version]:
                result.update(curves=profiles["high"], profiles=profiles, baseline=DEFAULT)
            self._json(200, result)
        elif path == "/api/vm-monitor":
            with VM_MONITOR_LOCK:
                settings = call("vm") if REMOTE else vm_monitor_settings()
            self._json(200, settings)
        elif path == "/api/display-state":
            try:
                self._json(200, public_document(admin=True))
            except (OSError, RuntimeError, ValueError, TypeError, KeyError):
                self._json(503, {"error": "display unavailable"})
        elif path == "/api/frame.png":
            panel = call("state") if REMOTE else read_state()
            if panel is None:
                self._json(503, {"error": "panel offline"})
                return
            try:
                frame_id = panel.get("frame_id")
                query = parse_qs(urlsplit(self.path).query)
                # The full-speed countdown may advance faster than status polling.
                # Take the latest frame on the same page and process, never a stale one.
                if (("instance" in query and query["instance"] != [(frame_id or "").split("-")[0]])
                        or ("page" in query and query["page"] != [panel["state"]])):
                    self._json(409, {"error": "frame changed"})
                    return
                image = (base64.b64decode(call("mirror", panel["state"], frame_id), validate=True)
                         if REMOTE else capture_frame(panel["state"], frame_id))
                current = call("state") if REMOTE else read_state()
                if (not current or current["state"] != panel["state"]
                        or current.get("frame_id") != frame_id):
                    self._json(503, {"error": "frame unavailable"})
                    return
                self._send(200, image, "image/png")
            except (OSError, RuntimeError, ValueError):
                _web_log("operation_error capture")
                self._json(503, {"error": "capture unavailable"})
        elif path == "/api/rgb":
            try:
                response = call("rgb") if REMOTE else request({"action": "rgb_state", "value": None})
                self._json(200, response) if response.get("ok") else self._json(503, {"error": "RGB unavailable"})
            except (OSError, ValueError):
                _web_log("operation_error rgb_read")
                self._json(503, {"error": "RGB unavailable"})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        if not self._allowed():
            return
        if not self._origin_ok():
            self._json(403, {"error": "origin denied"})
            return
        path = urlsplit(self.path).path
        try:
            body = self._body()
        except (TimeoutError, OSError):
            self._json(408, {"error": "request timeout"})
            return
        except (ValueError, UnicodeError, TypeError):
            self._json(400, {"error": "invalid JSON"})
            return
        if path == "/api/login":
            address = self.client_address[0]
            now = time.time()
            with AUTH_LOCK:
                attempts = [when for when in FAILURES.get(address, []) if now - when < 900]
                FAILURES[address] = attempts
                blocked = len(attempts) >= 5
            if blocked:
                self._json(429, {"error": "too many attempts"})
                return
            with AUTH_LOCK:
                try:
                    record = json.loads(ADMIN_FILE.read_text(encoding="utf-8"))
                    valid = isinstance(body, dict) and isinstance(body.get("password"), str) and verify_password(body["password"], record)
                except (OSError, ValueError):
                    valid = False
                if not valid:
                    FAILURES.setdefault(address, []).append(now)
                else:
                    token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(24)
                    FAILURES.pop(address, None)
                    SESSIONS[token] = (now + 8 * 3600, csrf)
            if not valid:
                self._json(401, {"error": "invalid credentials"})
                return
            self._json(200, {"ok": True, "csrf": csrf},
                       {"Set-Cookie": self._session_cookie(token)})
            return
        session = self._session()
        if session is None:
            self._json(401, {"error": "login required"})
            return
        if not hmac.compare_digest(self.headers.get("X-R1-CSRF", ""), session[1]):
            self._json(403, {"error": "CSRF denied"})
            return
        try:
            if path == "/api/logout":
                with AUTH_LOCK:
                    SESSIONS.pop(session[0], None)
                self._json(200, {"ok": True}, {"Set-Cookie": self._session_cookie("", max_age=0)})
            elif path == "/api/password":
                if not isinstance(body, dict) or set(body) != {"current", "new"}:
                    raise ValueError("invalid password request")
                change_admin_password(body["current"], body["new"])
                self._json(200, {"ok": True}, {"Set-Cookie": self._session_cookie("", max_age=0)})
            elif path == "/api/memory":
                if not memory_display.valid(body):
                    raise ValueError("invalid memory preference")
                settings = call("memory", body) if REMOTE else memory_settings(body)
                if settings.get("nominal_memory_gib", -1) != body["nominal_memory_gib"]:
                    raise ValueError("memory preference not confirmed")
                self._json(200, {"ok": True, **settings})
            elif path == "/api/theme":
                if not isinstance(body, dict) or set(body) != {"theme"}:
                    raise ValueError("invalid theme request")
                if body["theme"] not in SELECTABLE_THEMES:
                    raise ValueError("theme is not selectable")
                with THEME_LOCK:
                    if REMOTE:
                        call("theme", body["theme"])
                    else:
                        save_theme(body["theme"])
                self._json(200, {"ok": True, "theme": (call("theme") if REMOTE else load_theme())})
            elif path == "/api/vm-monitor":
                if not isinstance(body, dict) or set(body) not in ({"vmids"}, {"vmids", "labels"}):
                    raise ValueError("invalid VM request")
                selection = vm_monitor.validate_selection(body["vmids"])
                with VM_MONITOR_LOCK:
                    settings = call("vm") if REMOTE else vm_monitor_settings()
                    if not settings["available"]:
                        self._json(503, {"error": "虚拟机清单暂不可用，请刷新后重试"})
                        return
                    labels = vm_monitor.validate_labels(body.get("labels", settings["labels"]))
                    allowed = set(settings["vmids"] + settings["selected"])
                    if not set(selection) <= allowed or not set(labels) <= {str(v) for v in allowed} | set(settings["labels"]):
                        self._json(400, {"error": "虚拟机清单已变化，请刷新后重试"})
                        return
                    if REMOTE:
                        call("selection", list(selection), labels)
                    else:
                        atomic_json(vm_monitor.SELECTION_FILE, {"vmids": list(selection), "labels": labels})
                self._json(200, {"ok": True, **settings, "selected": list(selection), "labels": labels})
            elif path == "/api/panel":
                if not isinstance(body, dict) or set(body) != {"action", "value"}:
                    raise ValueError("invalid panel command")
                if body["action"] not in ("page", "brightness", "tap"):
                    raise ValueError("invalid panel action")
                result = call("panel", body) if REMOTE else request(body)
                if result.get("ok"):
                    self._json(200, result)
                else:
                    self._json(400, {"error": "panel command rejected"})
            elif path == "/api/fan/mode":
                if (not isinstance(body, dict) or set(body) != {"mode"}
                        or body["mode"] not in ("high", "low", "full", "auto")):
                    raise ValueError("invalid fan mode")
                status = call("mode", body["mode"])
                self._json(200, {"ok": True, "status": status})
            elif path == "/api/fan/curves":
                if (not isinstance(body, dict)
                        or set(body) - {"curve_id"} not in ({"version", "cpu", "drive"},
                                             {"profile", "version", "cpu", "drive"})):
                    raise ValueError("invalid curve request")
                profile = body.get("profile", "high")
                if profile not in PROFILES:
                    raise ValueError("invalid fan profile")
                record = {key: body[key] for key in ("version", "cpu", "drive")}
                expected = body.get("curve_id")
                if "curve_id" in body and (not isinstance(expected, str) or not re.fullmatch("[0-9a-f]{16}", expected)):
                    raise ValueError("invalid curve version")
                after, wanted = call("curve", record, profile, expected)
                self._json(200, {"ok": True, "profiles": {profile: after},
                                 "curves": after, "profile": profile, "curve_id": wanted})
            elif path == "/api/rgb":
                if not isinstance(body, dict) or set(body) != {"mode", "red", "green", "blue"}:
                    raise ValueError("invalid RGB request")
                value = [body[name] for name in ("mode", "red", "green", "blue")]
                result = call("rgb", value) if REMOTE else request({"action": "rgb", "value": value})
                self._json(200, result) if result.get("ok") else self._json(400, {"error": "RGB command rejected"})
            else:
                self._json(404, {"error": "not found"})
        except CurveConflict as error:
            self._json(409, {"error": str(error)})
        except CurveUpdateError as error:
            _web_log("operation_error curve_update")
            self._json(503, {"error": str(error)})
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            _web_log("operation_error command")
            self._json(400, {"error": "command rejected or unavailable"})


def main():
    global PUBLIC_COLLECTOR
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("init", "serve"))
    parser.add_argument("--host", default="0.0.0.0",
                        help="bind address; 0.0.0.0 listens on all interfaces so the panel "
                             "is reachable via whatever LAN IP the host happens to have")
    parser.add_argument("--port", type=int, default=8080, help="TCP port to serve on")
    parser.add_argument("--tls", action="store_true",
                        help="serve over HTTPS using the init-generated or a supplied cert/key")
    parser.add_argument("--tls-name", default="localhost", help="certificate IP or DNS name for init --tls")
    parser.add_argument("--cert", default=None, help="TLS certificate path (used with --tls)")
    parser.add_argument("--key", default=None, help="TLS private key path (used with --tls)")
    args = parser.parse_args()
    if os.geteuid() == 0:
        raise RuntimeError("run Web as r1-web, never root")
    if not REMOTE:
        raise RuntimeError("use the standalone Web entry point")
    if args.action == "init":
        initialize(tls=args.tls, tls_name=args.tls_name)
        return
    if not ADMIN_FILE.is_file():
        raise RuntimeError("run init before serving")
    context = None
    if args.tls:
        cert, key = Path(args.cert or CERT_FILE), Path(args.key or KEY_FILE)
        if not all(path.is_file() for path in (cert, key)):
            raise RuntimeError("TLS certificate/key missing; run init or supply --cert and --key")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(str(cert), str(key))
    server = BoundedHTTPServer((args.host, args.port), Handler, context=context)
    PUBLIC_COLLECTOR = SnapshotCollector(collect_public_frames, interval=15, empty=dict)
    PUBLIC_COLLECTOR.start()
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        PUBLIC_COLLECTOR.stop()
        server.server_close()


if __name__ == "__main__":
    main()

