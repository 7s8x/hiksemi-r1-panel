"""Systemd-activated local controller. Never bind a TCP listener."""
import base64
import os
import pwd
import re
import socket
import struct
import threading

from r1_web_ipc import fan_write, REQUEST_LIMIT, REPLY_LIMIT, CurveConflict, CurveUpdateError, receive, send


def dispatch(message):
    import r1_web as web
    from r1_panel_repository import validate_command
    if not isinstance(message, list):
        raise ValueError("invalid request")
    match message:
        case ["display", bool(names)]:
            return web.public_snapshot(include_vm_names=names)
        case ["health"]:
            return web.read_snapshot().get("freshness", {})
        case ["status"]:
            profiles, version = web.PROFILE_CACHE.read()
            return web.read_state(), web.control_status(), profiles, version, web.RGB_VERIFIED.exists()
        case ["state"]:
            return web.read_state()
        case ["mirror", state, frame]:
            current = web.read_state()
            if not current or state != current["state"] or frame != current.get("frame_id"):
                raise ValueError("stale frame")
            image = web.capture_frame(state, frame)
            return base64.b64encode(image).decode("ascii")
        case ["history", int(cursor)] if type(cursor) is int and 0 <= cursor < 10**10 and cursor % 60 == 0:
            return web.HISTORY.get(cursor)
        case ["vm"]:
            return web.vm_monitor_settings()
        case ["selection", ids, labels]:
            with web.VM_MONITOR_LOCK:
                settings = web.vm_monitor_settings()
                selection = web.vm_monitor.validate_selection(ids)
                labels = web.vm_monitor.validate_labels(labels)
                allowed = set(settings["vmids"] + settings["selected"])
                if (not settings["available"] or not set(selection) <= allowed
                        or not set(labels) <= {str(v) for v in allowed} | set(settings["labels"])):
                    raise ValueError("inventory changed")
                web.atomic_json(web.vm_monitor.SELECTION_FILE, {"vmids": selection, "labels": labels})
        case ["memory"]:
            return web.memory_settings()
        case ["memory", dict() as record]:
            return web.memory_settings(record)
        case ["theme"]:
            return web.load_theme()
        case ["theme", name] if name in web.SELECTABLE_THEMES:
            with web.THEME_LOCK:
                web.save_theme(name)
        case ["panel", cmd]:
            action, _ = validate_command(cmd)
            if action not in ("page", "tap", "brightness"):
                raise ValueError("unsupported panel command")
            return web.request(cmd)
        case ["rgb"]:
            return web.request({"action": "rgb_state", "value": None})
        case ["rgb", value] if web.valid_rgb_state(value) is not None:
            return web.request({"action": "rgb", "value": value})
        case ["mode", mode] if mode in ("high", "low", "full", "auto"):
            return fan_write(message)
        case ["curve", record, profile, expected] if profile in web.PROFILES:
            from r1_fan_config import validate
            if expected is not None and not re.fullmatch("[0-9a-f]{16}", expected):
                raise ValueError("invalid version")
            validate(record, profile)
            try:
                return fan_write(message)
            finally:
                web.PROFILE_CACHE.invalidate()
        case _:
            raise ValueError("unsupported request")


def peer_uid(conn):
    return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[1]


def handle(conn, uid):
    conn.settimeout(3)
    if uid <= 0 or peer_uid(conn) != uid:
        return
    try:
        result = dispatch(receive(conn, REQUEST_LIMIT))
        reply = {"result": result}
    except CurveConflict as exc:
        reply = {"error": "conflict", "message": str(exc)}
    except CurveUpdateError as exc:
        reply = {"error": "curve", "message": str(exc)}
    except (OSError, ValueError, RuntimeError, TypeError, KeyError, OverflowError):
        reply = {"error": "unavailable"}
    send(conn, reply, REPLY_LIMIT)
    import r1_web as web
    if web.WEB_METRICS:
        web.emit_web_metrics()


def main():
    if os.environ.get("LISTEN_PID") != str(os.getpid()) or os.environ.get("LISTEN_FDS") != "1":
        raise RuntimeError("requires socket activation")
    uid = pwd.getpwnam("r1-web").pw_uid
    listener = socket.socket(fileno=3)
    listener.set_inheritable(False)
    if listener.family != socket.AF_UNIX or listener.type != socket.SOCK_STREAM:
        raise RuntimeError("unexpected listener")
    slots = threading.BoundedSemaphore(8)

    def worker(conn):
        try:
            with conn:
                handle(conn, uid)
        except (OSError, ValueError):
            pass
        finally:
            slots.release()

    while True:
        slots.acquire()
        conn, _ = listener.accept()
        threading.Thread(target=worker, args=(conn,)).start()


if __name__ == "__main__":
    main()
