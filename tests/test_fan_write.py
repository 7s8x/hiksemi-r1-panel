"""Exercise the on-demand configuration boundary without a device or a service."""
from contextlib import ExitStack
from pathlib import Path
import socket
import struct
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

import r1_fan_config as cfg
import r1_fan_control_ipc as modes
import r1_fan_write as writer
import r1_web as web
import r1_web_control as broker
import r1_web_ipc as ipc


class FanWriteTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.mode = root / "mode"
        self.status = root / "run" / "status.json"
        self.status.parent.mkdir()
        stack.enter_context(patch.object(writer, "STATUS_FILE", self.status))
        stack.enter_context(patch.object(cfg, "CONFIG_FILE", root / "high"))
        stack.enter_context(patch.object(cfg, "LOW_CONFIG_FILE", root / "low"))
        stack.enter_context(patch.object(writer, "control_status",
                                       side_effect=lambda: modes.control_status(self.mode, self.status)))
        stack.enter_context(patch.object(writer, "request_mode",
                                       side_effect=lambda value: modes.request_mode(value, self.mode)))

    def live(self):
        modes.publish_status("high", 150, self.status, curve_id=cfg.bundle_digest())

    def test_offline_fails_before_any_write(self):
        for msg in (["mode", "low"], ["curve", cfg.DEFAULT, "high", None]):
            with self.assertRaises(RuntimeError):
                writer.dispatch(msg)
        self.assertFalse(self.mode.exists())
        self.assertFalse(cfg.CONFIG_FILE.exists())

    def test_only_two_operations_no_paths(self):
        self.live()
        for msg in (["rgb"], ["mode", "high", "/other"], ["mode", "off"],
                    ["curve", cfg.DEFAULT, "other", None], ["curve", {}, "low", None],
                    ["curve", cfg.DEFAULT, "low", "bad"], ["curve", cfg.DEFAULT, "high", None, 1]):
            with self.subTest(msg=msg), self.assertRaises(ValueError):
                writer.dispatch(msg)
        self.assertFalse(self.mode.exists())
        self.assertFalse(cfg.LOW_CONFIG_FILE.exists())

    def test_locked_curve_does_not_block_mode(self):
        self.live()
        with writer.exclusive("curve"):
            with self.assertRaises(ipc.CurveConflict):
                writer.dispatch(["curve", cfg.DEFAULT, "high", None])
            self.assertEqual(writer.dispatch(["mode", "low"])["desired"], "low")
            writer.dispatch(["mode", "full"])
            original = self.mode.read_bytes()
            self.assertEqual(writer.dispatch(["mode", "full"])["return_to"], "low")
            self.assertEqual(self.mode.read_bytes(), original)
        self.assertEqual(writer.dispatch(["mode", "auto"])["desired"], "high")

    def test_concurrent_mode_rejected_without_write(self):
        self.live()
        with writer.exclusive("mode"), self.assertRaises(ipc.CurveConflict):
            writer.dispatch(["mode", "low"])
        self.assertFalse(self.mode.exists())

    def test_untrusted_peer_denied_before_decode(self):
        conn = Mock(family=socket.AF_UNIX, type=socket.SOCK_STREAM)
        conn.getsockopt.return_value = struct.pack("3i", 58, 999, 0)
        with patch.object(socket, "SO_PEERCRED", 17, create=True):
            writer.handle(conn)
        conn.recv.assert_not_called()
        conn.sendall.assert_not_called()

    def test_no_retry_or_local_fallback(self):
        with patch.object(ipc, "exchange", side_effect=TimeoutError) as exchange, \
                patch.object(writer, "request_mode") as write:
            with self.assertRaises(ipc.CurveUpdateError):
                broker.dispatch(["mode", "full"])
            exchange.assert_called_once()
            write.assert_not_called()

    def test_real_stream_success_conflict_and_rollback(self):
        self.live()
        address = str(self.mode.parent / "sock")
        # Use a short path on macOS, whose Unix address limit is 104 bytes.
        with socket.socket(socket.AF_UNIX) as listener, patch.object(ipc, "FAN_ADDRESS", address):
            listener.bind(address)
            listener.listen()
            listener.settimeout(3)
            def serve():
                conn, _ = listener.accept()
                with conn:
                    wrapper = Mock(wraps=conn, family=conn.family, type=conn.type)
                    wrapper.getsockopt.return_value = struct.pack("3i", 123, 0, 0)
                    writer.handle(wrapper)
            def send(msg):
                worker = threading.Thread(target=serve, daemon=True)
                worker.start()
                try:
                    return broker.dispatch(msg)
                finally:
                    worker.join(4)
                    self.assertFalse(worker.is_alive())
            with patch.object(socket, "SO_PEERCRED", 17, create=True):
                self.assertEqual(send(["mode", "low"])["desired"], "low")
                version = cfg.bundle_digest()
                self.assertEqual(send(["curve", cfg.DEFAULT, "high", version])[1], version)
                with self.assertRaises(ipc.CurveConflict):
                    send(["curve", cfg.DEFAULT, "low", "0"*16])
                with patch.object(writer, "wait_curve_id", side_effect=[False, True]), \
                        self.assertRaisesRegex(ipc.CurveUpdateError, "restored and acknowledged"):
                    send(["curve", cfg.DEFAULT, "low", version])
                self.assertIsNone(web.PROFILE_CACHE.entry)

    def test_run_is_read_only(self):
        root = Path(writer.__file__).parent
        for unit in ("r1-web.service", "r1-web-control.service", "r1-fan-write@.service"):
            with self.subTest(unit=unit):
                lines = (root/unit).read_text().splitlines()
                self.assertIn("ReadOnlyPaths=/run", lines)
                for line in lines:
                    if line.startswith("ReadWritePaths="):
                        for path in line.partition("=")[2].split():
                            self.assertFalse(Path(path.lstrip("-+")).is_relative_to("/run"))

    def test_unit_boundaries(self):
        root = Path(writer.__file__).parent
        control = (root/"r1-web-control.service").read_text()
        self.assertEqual([s for s in control.splitlines() if s.startswith("ReadWritePaths=")],
                         ["ReadWritePaths=/var/lib/r1-web"])
        self.assertIn("ReadOnlyPaths=/var/lib/r1-fan-curve", control)
        self.assertIn("Wants=r1-fan-write.socket", control)
        self.assertIn("-"+ipc.FAN_ADDRESS, (root/"r1-web.service").read_text())
        sock = (root/"r1-fan-write.socket").read_text()
        for flag in ("Accept=yes", "SocketMode=0600", "ListenStream="+ipc.FAN_ADDRESS, "MaxConnections=4"):
            self.assertIn(flag, sock)
        service = (root/"r1-fan-write@.service").read_text()
        for flag in ("PrivateDevices=yes", "PrivateNetwork=yes", "StandardInput=socket",
                     "ProtectSystem=strict", "ReadWritePaths=/var/lib/r1-fan-curve", "CapabilityBoundingSet="):
            self.assertIn(flag, service)
