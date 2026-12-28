"""Exercise P0 transport with local sockets and synthetic device responses only."""
import http.client
import json
import os
from pathlib import Path
import socket
import struct
from contextlib import closing
from tempfile import TemporaryDirectory
import time
import unittest
from unittest.mock import patch, Mock

import r1_web as web
import r1_web_control as broker
import r1_web_ipc as ipc
from test_web_hardening import serving


class SeparationTests(unittest.TestCase):
    def test_memory_override_inheritance_and_write_failure(self):
        key = "nominal_memory_gib"
        with (TemporaryDirectory() as tmp,
              patch.object(web.memory_display, "PREFERENCE", Path(tmp) / "memory.json") as path,
              patch.object(web, "read_snapshot", return_value={"mem_total": 15.2})):
            self.assertNotIn(key, broker.dispatch(["memory"]))
            for raw in (b'\xff', b'[]', b'{"nominal_memory_gib":false}',
                        b'{"nominal_memory_gib":16,"extra":1}',
                        b'{"nominal_memory_gib":16}' + b' ' * 256):
                path.write_bytes(raw)
                self.assertNotIn(key, broker.dispatch(["memory"]))
            broker.dispatch(["memory", {key: None}])
            self.assertIsNone(broker.dispatch(["memory"])[key])
            with patch.object(web.os, "replace", side_effect=OSError("write failed")):
                with self.assertRaises(OSError):
                    broker.dispatch(["memory", {key: 16}])
            self.assertIsNone(broker.dispatch(["memory"])[key])
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_memory_admin_and_controller(self):
        from dataclasses import replace
        from r1_display_refresh import DisplayRefresh
        from r1_web_views import information_values
        from ui_preview import demo_data

        data = {**demo_data(), "mem_total": 15.2, "mem_used": 2.4}
        site = replace(web.SITE, nominal_memory_gib=16)
        with (TemporaryDirectory() as tmp, serving() as server,
              patch.object(web.memory_display, "PREFERENCE", Path(tmp) / "memory.json"),
              patch.object(web, "SITE", site), patch("r1_web_views.SITE", site),
              patch.object(web, "read_snapshot", return_value=data),
              patch.object(web, "control_status", return_value={}),
              patch.object(web, "request", return_value={}),
              patch.dict(web.SESSIONS, {"test": (time.time()+60, "csrf")}, clear=True),
              patch("r1_display_refresh.paint_svg") as paint):
            origin = f"http://127.0.0.1:{server.server_port}"
            admin = {"Cookie": "r1session=test", "Origin": origin, "Content-Type": "application/json"}
            write = {**admin, "X-R1-CSRF": "csrf"}

            def send(headers, body=None, expected=200):
                with closing(http.client.HTTPConnection(*server.server_address, timeout=2)) as conn:
                    conn.request("GET" if body is None else "POST", "/api/memory",
                                 None if body is None else json.dumps(body), headers)
                    reply = conn.getresponse()
                    self.assertEqual(reply.status, expected)
                    return json.loads(reply.read())

            key = "nominal_memory_gib"
            path = web.memory_display.PREFERENCE
            panel = DisplayRefresh()
            send({}, expected=401)
            send({"Origin": origin, "Content-Type": "application/json"}, {key: 32}, 401)
            send(admin, {key: 32}, 403)
            self.assertEqual(send(admin)[key], 16)
            for record in ({}, {key: 16, "path": "x"}, *({key: v} for v in
                           (False, 0, -1, 8, 15.5, 10001, "16", [], {}))):
                send(write, record, 400)
                with self.assertRaises(ValueError):
                    broker.dispatch(["memory", record])
            self.assertFalse(path.exists())
            self.assertTrue(panel.refresh(None, data, "panel", Mock()))
            for value, display in ((32, "32"), (None, "15"), (16, "16")):
                with (patch.object(web, "REMOTE", True),
                      patch.object(web, "call", side_effect=lambda *args: broker.dispatch(list(args)))):
                    self.assertEqual(send(write, {key: value})[key], value)
                    self.assertEqual(send(admin)[key], value)
                self.assertEqual(json.loads(path.read_text()), {key: value})
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                snapshot = broker.dispatch(["display", True])
                values = information_values(snapshot)
                self.assertEqual((values["MEM_TOTAL"], values["MEM_USED"]), (display, "2.4"))
                self.assertTrue(panel.refresh(None, data, "panel", Mock()))
                self.assertEqual(paint.call_args.args[1], web.render_values(
                    "panel", information_values({**data, key: value}), None))
            path.write_text("broken")
            self.assertEqual(send(admin)[key], 16)
            data["mem_total"] = None
            send(write, {key: 32}, 400)
            self.assertIsNone(send(write, {key: None})[key])
            self.assertEqual(information_values(web.public_snapshot())["MEM_TOTAL"], "--")

    def test_root_cannot_start_web_or_init(self):
        for action in ("serve", "init"):
            with patch("sys.argv", ["web", action]), patch("os.geteuid", return_value=0), \
                    patch.object(web, "REMOTE", True), self.assertRaisesRegex(RuntimeError, "never root"):
                web.main()

    def test_wrong_peer_never_reaches_dispatch(self):
        conn, other = socket.socketpair()
        with conn, other, patch.object(broker, "peer_uid", return_value=42), \
                patch.object(broker, "dispatch") as handler:
            broker.handle(conn, 43)
            broker.handle(conn, 0)
            handler.assert_not_called()

    def test_linux_credential_layout(self):
        conn = Mock()
        conn.getsockopt.return_value = struct.pack("3i", 23, 456, 70)
        with patch.object(socket, "SO_PEERCRED", 17, create=True):
            self.assertEqual(broker.peer_uid(conn), 456)
        if hasattr(socket, "SO_PEERCRED"):
            a, b = socket.socketpair()
            with a, b:
                self.assertEqual(broker.peer_uid(a), os.getuid())

    def test_round_trip_and_rejection(self):
        for msg, ok in ((["panel", {"action":"page","value":"fans"}], True),
                        (["panel", {"action":"rgb_state","value":None}], False),
                        (["mode","full","/tmp/x"], False)):
            a, b = socket.socketpair()
            with a, b, patch.object(broker, "peer_uid", return_value=501), \
                    patch.object(web, "request", return_value={"ok":True}) as request:
                ipc.send(a, msg, ipc.REQUEST_LIMIT)
                broker.handle(b, 501)
                self.assertEqual("result" in ipc.receive(a, ipc.REPLY_LIMIT), ok)
                self.assertEqual(request.call_count, int(ok))

    def test_lengths(self):
        for size in (0, ipc.REQUEST_LIMIT+1):
            a, b = socket.socketpair()
            with a, b, self.assertRaises(ValueError):
                a.sendall(struct.pack("!I", size))
                ipc.receive(b, ipc.REQUEST_LIMIT)

    def test_strict_allowlist(self):
        with patch.object(web, "request") as request, patch.object(broker, "fan_write") as curve:
            for msg in (["exec","id"],["history",-60],["history",True],["history",61],
                        ["panel",{"action":"brightness","value":101}],
                        ["panel",{"action":"tap","value":[376,0]}],
                        ["rgb",[1,0,-1,0]],["rgb",[False,0,0,0]],["theme","current"],
                        ["curve",{}, "low",None],["mode","manual"],["vm","/etc"]):
                with self.subTest(msg=msg), self.assertRaises(ValueError):
                    broker.dispatch(msg)
            request.assert_not_called()
            curve.assert_not_called()

    def test_server_filters_snapshot(self):
        with patch.object(web, "read_snapshot", return_value={"storage":[[["1TB","SSD","secret"],40]],
                "vm_names":{"100":"hidden"}, "extra":"secret"}), patch.object(web, "control_status", return_value={}), \
                patch.object(web, "request", return_value={}):
            data = broker.dispatch(["display", True])
            self.assertNotIn("secret", json.dumps(data))
            self.assertNotIn("vm_names", data)

    def test_mirror_stale_and_vm_inventory(self):
        with patch.object(web, "read_state", return_value={"state":"off"}), \
                patch.object(web, "capture_frame") as capture, self.assertRaises(ValueError):
            broker.dispatch(["mirror","panel",None])
        capture.assert_not_called()
        with patch.object(web, "vm_monitor_settings", return_value=dict(available=True, vmids=[100], selected=[], labels={})), \
                patch.object(web, "atomic_json") as save:
            with self.assertRaises(ValueError):
                broker.dispatch(["selection",[111],{}])
            save.assert_not_called()
            broker.dispatch(["selection",[100],{"100":{"mode":"pve"}}])
            self.assertEqual(save.call_args.args[0], web.vm_monitor.SELECTION_FILE)

    def test_remote_http(self):
        with serving() as server, patch.object(web, "REMOTE", True), \
                patch.object(web, "call") as call, patch.dict(web.SESSIONS, {"test":(time.time()+60,"csrf")}):
            def get(path, auth=True):
                with closing(http.client.HTTPConnection(*server.server_address, timeout=2)) as conn:
                    conn.request("GET", path, headers={"Cookie":"r1session=test"} if auth else {})
                    response = conn.getresponse()
                    return response.status, response.read()
            self.assertEqual(get("/api/frame.png",False)[0],401)
            call.assert_not_called()
            panel = {"state":"fans"}
            call.side_effect = [panel, "cG5n", panel]
            self.assertEqual(get("/api/frame.png"),(200,b"png"))
            call.side_effect = [{"rows":[]}]
            self.assertEqual(get("/api/history?after=60")[0],200)
            call.assert_called_with("history",60)
            call.side_effect = OSError()
            self.assertEqual(get("/api/status")[0],503)

    def test_web_cannot_access_direct_rrd_or_panel_config(self):
        root = Path(web.__file__).parent
        unit = (root / "r1-web.service").read_text()
        hidden = {p for line in unit.splitlines() if line.startswith("InaccessiblePaths=")
                  for p in line.split("=", 1)[1].split()}
        self.assertTrue({"-/run/rrdcached.sock", "-/var/lib/rrdcached", "-/var/lib/r1-panel"} <= hidden)
        self.assertIn("Environment=R1_SITE_CONFIG=/etc/r1-panel/web-site.json", unit)

    def test_broker_does_not_force_optional_site(self):
        import r1_site_config as site
        unit = (Path(web.__file__).parent / "r1-web-control.service").read_text()
        self.assertNotIn("R1_SITE_CONFIG=", unit)
        with patch.dict(os.environ, {}, clear=True), patch.object(Path, "read_text", side_effect=FileNotFoundError):
            self.assertEqual(site.load_site(), site.SiteConfig())
            with self.assertRaises(ValueError):
                site.load_site("/missing/explicit-site.json")

    def test_web_unit(self):
        root = Path(web.__file__).parent
        unit = (root/"r1-web.service").read_text()
        for flag in ("User=r1-web", "PrivateDevices=yes", "ProtectHome=yes", "StateDirectory=r1-web-private"):
            self.assertIn(flag,unit)
        self.assertNotIn("DeviceAllow=",unit)
        self.assertNotIn("ReadWritePaths=",unit)
        self.assertIn("SocketMode=0660",(root/"r1-web-control.socket").read_text())

    def test_local_http_to_unix_socket(self):
        import tempfile
        import threading
        from unittest.mock import call
        with tempfile.TemporaryDirectory() as folder, socket.socket(socket.AF_UNIX) as listener, \
                patch.object(ipc, "ADDRESS", folder+"/ipc"), patch.object(broker,"peer_uid",return_value=501), \
                patch.object(web, "REMOTE", True), patch.object(web,"request",return_value={"ok":True}) as panel, \
                patch.dict(web.SESSIONS, {"test":(time.time()+60,"csrf")}), serving() as server:
            listener.bind(ipc.ADDRESS)
            listener.listen()
            listener.settimeout(3)
            def work():
                conn, _ = listener.accept()
                with conn:
                    broker.handle(conn,501)
            worker = threading.Thread(target=work)
            worker.start()
            for action, status in (("rgb_state",400),("brightness",200)):
                with closing(http.client.HTTPConnection(*server.server_address, timeout=2)) as conn:
                    conn.request("POST","/api/panel",json.dumps({"action":action,"value":50}),
                                 {"Cookie":"r1session=test","Content-Type":"application/json",
                                  "Origin":f"http://127.0.0.1:{server.server_port}","X-R1-CSRF":"csrf"})
                    response = conn.getresponse()
                    response.read()
                    self.assertEqual(response.status,status)
            worker.join(3)
            self.assertEqual(panel.call_args_list,[call({"action":"brightness","value":50})])

    def test_valid_control_and_history(self):
        with patch.object(broker, "fan_write") as forward, patch.object(web, "HISTORY") as history, \
                patch.object(web, "request") as request:
            broker.dispatch(["mode","full"])
            forward.assert_called_once_with(["mode","full"])
            broker.dispatch(["history",120])
            history.get.assert_called_once_with(120)
            broker.dispatch(["rgb",[2,100,0,255]])
            request.assert_called_once_with({"action":"rgb","value":[2,100,0,255]})
            broker.dispatch(["curve",web.DEFAULT,"high","a"*16])
            forward.assert_called_with(["curve",web.DEFAULT,"high","a"*16])
