"""Handle one root-only accepted socket. No HTTP, framebuffer or PWM access."""
from contextlib import contextmanager
import fcntl
import os
import re
import socket
import struct
import time

from r1_fan_config import PROFILES, bundle_digest, config_path, load, load_profiles, save, validate
from r1_fan_control_ipc import STATUS_FILE, control_status, request_mode
from r1_web_ipc import CurveConflict, CurveUpdateError, receive, send, REQUEST_LIMIT


@contextmanager
def exclusive(kind):
    # Lock the stable directory inode, never a file replaced by an atomic write.
    # Separate lock namespaces let a full-speed request pass during curve ACK.
    directory = config_path("high").parent if kind == "curve" else STATUS_FILE.parent
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CurveConflict("已有操作正在进行，请刷新后重试") from None
        yield
    finally:
        os.close(fd)


def wait_curve_id(wanted: str, timeout: float = 12) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        current = control_status()
        if current["live"] and current.get("curve_id") == wanted:
            return True
        time.sleep(0.2)
    return False


def apply_curve(record: dict, profile: str, expected=None) -> tuple[dict, str]:
    """Serialize edits and confirm both application and any compensating write."""
    with exclusive("curve"):
        before = load_profiles()  # Reject bad sibling files before any mutation.
        after = validate(record, profile)
        wanted = bundle_digest(dict(before, **{profile: after}))
        previous_id = bundle_digest(before)
        if expected is not None and expected != previous_id:
            raise CurveConflict("曲线已被其他操作修改，请重置后再保存")
        if not control_status()["live"]:
            raise RuntimeError("fan controller offline")
        try:
            save(after, profile=profile)
            if not wait_curve_id(wanted):
                raise RuntimeError("curve acknowledgement timed out")
        except (OSError, RuntimeError, ValueError, KeyError, TypeError):
            try:
                save(before[profile], profile=profile)
                if load(profile=profile) != before[profile]:
                    raise RuntimeError("curve rollback readback mismatch")
                if not wait_curve_id(previous_id):
                    raise RuntimeError("curve rollback acknowledgement timed out")
            except (OSError, RuntimeError, ValueError, KeyError, TypeError):
                raise CurveUpdateError("curve update failed; rollback unconfirmed; inspect fan controller") from None
            raise CurveUpdateError("curve update failed; previous curves restored and acknowledged") from None
        return after, wanted


def dispatch(message):
    if not isinstance(message, list):
        raise ValueError("invalid request")
    match message:
        case ["mode", mode] if mode in ("high", "low", "full", "auto"):
            with exclusive("mode"):
                if not control_status()["live"]:
                    raise RuntimeError("fan controller offline")
                request_mode(mode)
                return control_status()
        case ["curve", record, profile, expected] if profile in PROFILES:
            if expected is not None and not re.fullmatch("[0-9a-f]{16}", expected):
                raise ValueError("invalid version")
            validate(record, profile)
            return apply_curve(record, profile, expected)
        case _:
            raise ValueError("unsupported operation")


def handle(conn):
    if conn.family != socket.AF_UNIX or conn.type != socket.SOCK_STREAM:
        raise RuntimeError("requires local stream")
    _, uid, _ = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
    if uid != 0:
        return
    conn.settimeout(2)
    try:
        reply = {"result": dispatch(receive(conn, REQUEST_LIMIT))}
    except CurveConflict as exc:
        reply = {"error": "conflict", "message": str(exc)}
    except CurveUpdateError as exc:
        reply = {"error": "curve", "message": str(exc)}
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, OverflowError):
        reply = {"error": "unavailable"}
    send(conn, reply, REQUEST_LIMIT)


if __name__ == "__main__":
    with socket.socket(fileno=0) as accepted:
        handle(accepted)
