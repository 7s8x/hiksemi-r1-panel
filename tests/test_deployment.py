import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import r1_deployment as dep
import r1_doctor as doctor


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.name = "r1-web.service"
        self.entry = self.root / dep.UNITS[self.name]
        self.entry.write_text("example")
        self.expected = {self.entry.name: dep.digest(self.entry)}
        self.fragment = self.root / self.name
        self.fragment.write_text("example")
        self.props = dict(Id=self.name, FragmentPath=str(self.fragment), LoadState="loaded",
                          ActiveState="active", NeedDaemonReload="no", User="r1-web",
                          MainPID="22", ExecStart=f"argv[]=/bin/python {self.entry} ; secret")
        (self.root / "22").mkdir()
        self.args = self.root / "22/cmdline"
        self.args.write_bytes(f"python\0{self.entry}\0secret".encode())

    def inspect(self):
        return dep.inspect_unit(self.name, self.props, self.expected, units=self.root, proc=self.root)

    def test_process_redaction_and_drift(self):
        self.assertEqual(self.inspect()["errors"], [])
        self.assertNotIn("secret", str(self.inspect()))
        self.args.write_bytes(b"python\0/old/r1_web.py")
        self.assertIn("process", self.inspect()["errors"])
        self.entry.write_text("changed")
        self.assertIn("entry", self.inspect()["errors"])

    def test_overrides_reload_and_user(self):
        self.props.update(DropInPaths="global.conf", NeedDaemonReload="yes", User="root")
        self.assertEqual(self.inspect()["errors"], ["drop_ins", "reload", "web_user"])
        self.props.update(DropInPaths="")
        (self.root / (self.name + ".d")).mkdir()
        self.assertIn("drop_ins", self.inspect()["errors"])

    def test_idle_control(self):
        self.name = "r1-web-control.service"
        path = self.root / self.name
        path.touch()
        script = self.root / dep.UNITS[self.name]
        script.write_text("example")
        self.expected[script.name] = dep.digest(script)
        self.props.update(Id=self.name, FragmentPath=str(path), MainPID="0", ActiveState="inactive",
                          ExecStart=f"argv[]=/bin/python {script} ;")
        self.assertFalse(self.inspect()["errors"])
        self.props.update(ActiveState="failed")
        self.assertIn("state", self.inspect()["errors"])

    def test_manifest_tamper(self):
        (self.root / "release-files.json").write_text(json.dumps(list(self.expected)))
        checks = self.root / "SHA256SUMS.txt"
        checks.write_text(f"{dep.digest(self.entry)}  {self.entry.name}\n")
        self.assertEqual(dep.manifest(self.root), self.expected)
        self.entry.write_text("modified")
        with self.assertRaises(ValueError):
            dep.manifest(self.root)
        checks.write_text("")
        with self.assertRaises(ValueError):
            dep.manifest(self.root)

    def test_web_config(self):
        site, web = self.root / "site", self.root / "web"
        site.write_text('{"nominal_memory_gib":16}')
        web.write_text(site.read_text())
        self.assertTrue(dep.web_config_matches(site, web))
        for data in ('{}', '{"node":"private","nominal_memory_gib":16}'):
            web.write_text(data)
            self.assertFalse(dep.web_config_matches(site, web))

    def test_next_kernel_does_not_replace_running_check(self):
        with patch("sys.argv", ["doctor", "--check-deployment", "--kernel", "next"]), \
                patch.object(dep, "audit", return_value=({}, True)), patch("builtins.print"), \
                patch.object(doctor, "check_driver_file", side_effect=[True, False]) as check:
            self.assertEqual(doctor.main(), 1)
            self.assertEqual([c.args[0] for c in check.call_args_list], [doctor.os.uname().release, "next"])
