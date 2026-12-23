"""One bounded JSON exchange per local connection. No automatic write retries."""
import json
import socket
import struct

FAN_ADDRESS = "/run/r1-fan-write.sock"

ADDRESS = "/run/r1-web-control.sock"
REQUEST_LIMIT = 16384
REPLY_LIMIT = 4 * 1024 * 1024


class CurveConflict(RuntimeError):
    pass


class CurveUpdateError(RuntimeError):
    pass


def send(conn, value, limit):
    data = json.dumps(value, allow_nan=False, separators=(",", ":")).encode()
    if len(data) > limit:
        raise ValueError("oversized message")
    conn.sendall(struct.pack("!I", len(data)) + data)


def receive(conn, limit):
    def exact(size):
        result = bytearray()
        while len(result) < size:
            chunk = conn.recv(size - len(result))
            if not chunk:
                raise OSError("short message")
            result.extend(chunk)
        return result
    size, = struct.unpack("!I", exact(4))
    if not 0 < size <= limit:
        raise ValueError("invalid message length")
    return json.loads(exact(size))


def call(op, *args):
    return exchange(ADDRESS, [op, *args], {"history": 50, "curve": 32}.get(op, 6))


def fan_write(message):
    try:
        return exchange(FAN_ADDRESS, message, 29 if message[0] == "curve" else 5)
    except (OSError, ValueError) as exc:
        raise CurveUpdateError("fan write unavailable or unconfirmed; check status") from exc


def exchange(address, message, timeout):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
        conn.settimeout(timeout)
        conn.connect(address)
        send(conn, message, REQUEST_LIMIT)
        reply = receive(conn, REPLY_LIMIT)
    if "result" in reply:
        return reply["result"]
    if reply.get("error") == "conflict":
        raise CurveConflict(reply["message"])
    if reply.get("error") == "curve":
        raise CurveUpdateError(reply["message"])
    raise OSError("control operation unavailable")
