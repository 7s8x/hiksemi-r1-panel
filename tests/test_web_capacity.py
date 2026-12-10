"""Capacity display uses measured bytes and rejects malformed guest output."""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import r1_storage_queries as capacity  # noqa: E402


class WebCapacityTests(unittest.TestCase):
    storage_list = json.dumps([
        {"storage": "local", "total": 1000, "used": 60, "avail": 900},
        {"storage": "local-lvm", "type": "lvmthin", "active": 0, "total": 0},
    ])
    rrd_sample = json.dumps([{"time": 1000, "total": 9000, "used": 440},
                             {"time": 1060}])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)
        self.config = self.directory / "storage.cfg"
        self.definitions = (f"dir: local\n\tpath {self.directory}\n\tcontent backup,iso\n\n"
                            "lvmthin: local-lvm\n\tvgname pve\n\tthinpool data\n")
        config = patch.object(capacity, "PVE_STORAGE_CONFIG", self.config)
        node = patch.object(capacity.socket, "gethostname", return_value=capacity.SITE.node + ".example")
        for mock in (config, node):
            mock.start()
            self.addCleanup(mock.stop)

    def test_verified_storage_pair_reads_statvfs_and_direct_rrd_only(self):
        self.config.write_text(self.definitions + "\tnodes other," + capacity.SITE.node + "\n")
        info = SimpleNamespace(f_frsize=10, f_blocks=100, f_bfree=94, f_bavail=90)
        with patch.object(os, "statvfs", return_value=info) as stat, \
             patch.object(capacity, "_run", return_value=self.rrd_sample) as query, \
             patch.object(capacity.time, "time", return_value=1300):
            self.assertEqual(capacity.nvme_capacity(), (500, 9460, 5))
        stat.assert_called_once_with(self.directory)
        query.assert_called_once()
        self.assertEqual(query.call_args.kwargs["label"], "pve_storage_rrd_direct")

    def test_unverified_storage_configuration_uses_original_query(self):
        for config in (self.definitions + "\tdisable 1\n",
                       self.definitions + "\tnodes unrelated-node\n",
                       self.definitions.replace("lvmthin: local-lvm", "lvm: local-lvm"),
                       self.definitions.replace(str(self.directory), "relative/path"),
                       self.definitions + "\tvgname duplicate\n",
                       self.definitions + "\tthinpool other value\n",
                       self.definitions.replace("content backup,iso", "is_mountpoint 1"),
                       self.definitions + self.definitions):
            with self.subTest(config=config):
                self.config.write_text(config)
                with patch.object(capacity, "_pvesh_nvme_capacity", return_value=(1, 9, 10)) as legacy, \
                     patch.object(os, "statvfs", side_effect=AssertionError("unverified path queried")):
                    self.assertEqual(capacity.nvme_capacity(), (1, 9, 10))
                legacy.assert_called_once_with()

    def test_invalid_or_unreadable_directory_stats_use_original_query(self):
        self.config.write_text(self.definitions)
        invalid = SimpleNamespace(f_frsize=10, f_blocks=100, f_bfree=90, f_bavail=94)
        for result in (invalid, OSError("mount unavailable")):
            with self.subTest(result=result), patch.object(os, "statvfs", side_effect=[result]), \
                 patch.object(capacity, "_pvesh_nvme_capacity", return_value=(1, 9, 10)) as legacy:
                self.assertEqual(capacity.nvme_capacity(), (1, 9, 10))
                legacy.assert_called_once_with()

    def test_stale_direct_sample_uses_pvesh_without_retrying_direct(self):
        self.config.write_text(self.definitions)
        info = SimpleNamespace(f_frsize=10, f_blocks=100, f_bfree=94, f_bavail=90)
        fresh = self.rrd_sample.replace("1000", "1001")
        with patch.object(os, "statvfs", return_value=info), \
             patch.object(capacity, "_run", side_effect=[self.rrd_sample, self.storage_list, fresh]) as query, \
             patch.object(capacity.time, "time", return_value=1301):
            self.assertEqual(capacity.nvme_capacity(), (500, 9460, 5))
        self.assertEqual([call.kwargs["label"] for call in query.call_args_list],
                         ["pve_storage_rrd_direct", "pvesh_storage_list", "pvesh_storage_rrd"])

    def test_nvme_reads_recent_bytes(self):
        def run(args, _timeout, *, label):
            if label == "pvesh_storage_list":
                return ""
            total, used = (1000, 60) if "/local/" in args[2] else (9000, 440)
            return json.dumps([{"time": 1000, "total": total, "used": used}])

        with patch.object(capacity, "_run", side_effect=run), patch.object(capacity.time, "time", return_value=1100):
            self.assertEqual(capacity.nvme_capacity(), (500, 9500, 5))
        with patch.object(capacity, "_run", side_effect=run), patch.object(capacity.time, "time", return_value=1400):
            self.assertIsNone(capacity.nvme_capacity())

    def test_nvme_prefers_actual_available_bytes(self):
        def run(args, _timeout, *, label):
            self.assertEqual(label, "pvesh_storage_list")
            self.assertEqual(args[2], f"/nodes/{capacity.SITE.node}/storage")
            return json.dumps([
                {"storage": "local-lvm", "total": 9000, "used": 440, "avail": 8500},
                {"storage": "unconfigured", "total": 10, "used": 10, "avail": 0},
                {"storage": "local", "total": 1000, "used": 60, "avail": 900},
            ])

        with patch.object(capacity, "_run", side_effect=run) as query:
            self.assertEqual(capacity.nvme_capacity(), (500, 9400, 5))
        query.assert_called_once()

    def test_zero_thin_pool_status_uses_direct_rrd(self):
        def run(args, _timeout, *, label):
            if label == "pvesh_storage_list":
                return self.storage_list
            self.assertEqual(label, "pve_storage_rrd_direct")
            self.assertEqual(args[-1], f"pve-storage-9.0/{capacity.SITE.node}/local-lvm")
            return self.rrd_sample

        with patch.object(capacity, "_run", side_effect=run) as query, patch.object(capacity.time, "time", return_value=1300):
            self.assertEqual(capacity.nvme_capacity(), (500, 9460, 5))
        self.assertEqual(query.call_count, 2)

    def test_direct_rrd_unusable_response_uses_compatibility_api(self):
        for output in ("", "garbled", "{}", "[]", '[{"time":999,"total":9000,"used":440}]',
                       '[{"time":1301,"total":9000,"used":440}]'):
            with self.subTest(output=output), \
                 patch.object(capacity, "_run", side_effect=[self.storage_list, output, self.rrd_sample]) as query, \
                 patch.object(capacity.time, "time", return_value=1300):
                self.assertEqual(capacity.nvme_capacity(), (500, 9460, 5))
                args = query.call_args.args[0]
                self.assertEqual(query.call_args.kwargs["label"], "pvesh_storage_rrd")
                self.assertEqual(args[2:7], [f"/nodes/{capacity.SITE.node}/storage/local-lvm/rrddata",
                                            "--timeframe", "hour", "--cf", "AVERAGE"])

    def test_both_rrd_paths_reject_sample_older_than_300_seconds(self):
        with patch.object(capacity, "_run", side_effect=[self.storage_list, self.rrd_sample, self.rrd_sample]), \
             patch.object(capacity.time, "time", return_value=1301):
            self.assertIsNone(capacity.nvme_capacity())

    def test_disabled_store_does_not_reuse_rrd(self):
        rows = json.loads(self.storage_list)
        for row in rows:
            with self.subTest(storage=row["storage"]):
                row["enabled"] = 0
                with patch.object(capacity, "_run", return_value=json.dumps(rows)) as query:
                    self.assertIsNone(capacity.nvme_capacity())
                query.assert_called_once()
                del row["enabled"]

    def test_guest_accepts_only_valid_numeric_capacity(self):
        config = ("192.0.2.4", "fs", 100, Path("/key"), Path("/known"), 233)
        output = ("SATA 4 4\nCAPACITY 4 4 1000 40 960\n"
                  "CAPACITY 5 97 1000 970 30\n"
                  "CAPACITY 6 80 1000 1200 0\n"
                  "CAPACITY 7 10 1000 100 1000\n")
        with patch.object(capacity, "_run", return_value=output):
            self.assertEqual(capacity.guest_capacity(config),
                             {4: (40 * 1024, 960 * 1024, 4), 5: (970 * 1024, 30 * 1024, 97)})


if __name__ == "__main__":
    unittest.main()
