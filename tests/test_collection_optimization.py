"""Check shared capacity source and bounded host identity caching."""
import sys
import json
import subprocess
from types import SimpleNamespace
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import r1_panel_repository as panel
import r1_vm_status as vm


class CollectionOptimizationTests(unittest.TestCase):
    def test_vm_inventory_and_selection_are_independent(self):
        import r1_collection as shared
        from tempfile import TemporaryDirectory
        with patch.object(shared, 'vm_inventory', return_value={100:"RUNNING", 111:"RUNNING", 200:"STOPPED"}) as query:
            payload = shared.collect_slow('vm', ())
        query.assert_called_once_with({})
        record = {'schema': 1, 'boot': 'test', 'published_at': 100, 'groups': {
            'vm': {'valid': True, 'at': 100, 'interval': 60, 'data': json.loads(json.dumps(payload))}}}
        with TemporaryDirectory() as tmp:
            selection = Path(tmp) / 'vm-monitor.json'
            with patch.object(vm, 'SELECTION_FILE', selection):
                selection.write_text('{"vmids":[100,200]}')
                data = shared.decode_snapshot(record, now=100, boot='test')
                self.assertEqual(data['vm_inventory'], [100, 111, 200])
                self.assertEqual(data['vms'], [('VM 100','RUNNING'), ('VM 200','STOPPED')])
                record['groups']['vm']['data']['names'] = {'100': 'Synology'}
                selection.write_text('{"vmids":[100,200],"labels":{"100":{"mode":"pve"},"200":{"mode":"custom","name":"家庭助手"}}}')
                data = shared.decode_snapshot(record, now=100, boot='test')
                self.assertEqual(data['vm_display_names'], {'VM 100':'Synology'})
                record['groups']['vm']['valid'] = False
                data = shared.decode_snapshot(record, now=100, boot='test')
                self.assertNotIn('vm_inventory', data)
                self.assertNotIn('vm_display_names', data)
                self.assertEqual(data['vms'], [('VM 100','UNKNOWN'), ('VM 200','UNKNOWN')])
                selection.write_text('{"vmids":[]}')
                self.assertEqual(shared.decode_snapshot(record, now=100, boot='test')['vms'], [])

    def test_batch_vm_ids_order_and_paused_guest_meaning(self):
        records = [{"vmid": 111, "status": "running", "qmpstatus": "paused"},
                   {"vmid": 101, "status": "stopped"},
                   {"vmid": 100, "status": "stopped"}]
        with patch.object(vm.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(records))) as run:
            self.assertEqual(vm.vm_statuses(), {100: "STOPPED", 111: "RUNNING"})
        run.assert_called_once()

    def test_batch_vm_invalid_missing_duplicate_and_recovery(self):
        samples = ["bad json", "{}", '[{"vmid":100,"status":"running"},{"vmid":100,"status":"stopped"}]',
                   '[null,{"vmid":true,"status":"running"},{"vmid":111,"status":"bad"}]',
                   '[{"vmid":100,"status":"running"}]']
        with patch.object(vm.subprocess, "run", side_effect=[SimpleNamespace(stdout=s) for s in samples]):
            for _ in samples[:-1]:
                self.assertEqual(vm.vm_statuses(), {100: "UNKNOWN", 111: "UNKNOWN"})
            self.assertEqual(vm.vm_statuses(), {100: "RUNNING", 111: "UNKNOWN"})

    def test_batch_vm_timeout_does_not_reuse_running(self):
        with patch.object(vm.subprocess, "run", side_effect=[
                SimpleNamespace(stdout='[{"vmid":100,"status":"running"}]'),
                subprocess.TimeoutExpired("pvesh", 4)]):
            self.assertEqual(vm.vm_statuses()[100], "RUNNING")
            self.assertEqual(vm.vm_statuses()[100], "UNKNOWN")

    def test_screen_reads_shared_snapshot_without_host_queries(self):
        expected = {"storage_capacity": [(60, 940, 6), None], "vms": []}
        with patch.object(panel, "read_snapshot", return_value=expected) as read, \
             patch.object(panel, "discover_drives", side_effect=AssertionError("duplicate collection")), \
             patch("subprocess.run", side_effect=AssertionError("duplicate collection")):
            self.assertEqual(panel.screen_snapshot(), expected)
        read.assert_called_once_with()

    def test_identity_uses_only_cpu_label(self):
        import r1_collection as shared
        with patch('subprocess.run', side_effect=AssertionError('identity started a process')), \
             patch('r1_host_sampling.Path.read_text', return_value='model name : Intel(R) N100\ncpu cores : 4\n') as read, \
             patch('r1_host_sampling.os.cpu_count', return_value=4):
            for _ in range(2):
                self.assertEqual(shared.collect_slow('identity', ()), {'cpu_model': 'Intel N100 · 4C / 4T'})
        self.assertEqual(read.call_count, 2)

    def test_command_metrics_keep_failures_wall_and_measured_cpu_separate(self):
        from r1_command_metrics import ACTIVE_METRICS, CommandMetrics, run_command
        now = 0
        metrics = CommandMetrics(clock=lambda: now)
        runs = [SimpleNamespace(stdout="{}"), subprocess.CalledProcessError(1, "private"),
                subprocess.TimeoutExpired("private", 4), FileNotFoundError("private")]

        def execute(*args, **kwargs):
            nonlocal now
            now += 4
            outcome = runs.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        token = ACTIVE_METRICS.set(metrics)
        try:
            with patch('subprocess.run', side_effect=execute), \
                 patch('r1_command_metrics._child_cpu', side_effect=[0, 1, 1, 1.5, 1.5, 2.5, 2.5]):
                run_command('vm', ['private'], timeout=4)
                for error in (subprocess.CalledProcessError, subprocess.TimeoutExpired):
                    with self.assertRaises(error):
                        run_command('vm', ['private'], timeout=4)
                with self.assertRaises(FileNotFoundError):
                    run_command('storage', ['private'], timeout=4)
        finally:
            ACTIVE_METRICS.reset(token)

        with redirect_stdout(StringIO()) as output:
            metrics.flush()
            self.assertEqual(output.getvalue(), '')
            now = 300
            metrics.flush()
            metrics.flush(final=True)
        line, = output.getvalue().splitlines()
        self.assertNotIn('private', line)
        report = json.loads(line.removeprefix('collect_commands='))
        self.assertEqual(report['window_seconds'], 300)
        self.assertEqual(report['commands']['vm'], {
            'attempts': 3, 'failures': 2, 'failure_rate': 2 / 3,
            'wall_seconds': 12, 'wall_mean_seconds': 4, 'wall_max_seconds': 4,
            'cpu_seconds': 2.5, 'cpu_samples': 3,
        })
        self.assertIsNone(report['commands']['storage']['cpu_seconds'])
        self.assertEqual(report['commands']['storage']['cpu_samples'], 0)

    def test_old_fast_fields_are_ignored_without_invalidating_snapshot(self):
        import r1_collection as shared
        record = {'schema': 1, 'boot': 'test', 'published_at': 100, 'groups': {
            'fast': {'valid': True, 'at': 100, 'interval': 5, 'data': {
                'cpu': 48, 'storage_models': ['old model'], 'fan_basis': [50, 32, 4],
                'nvme': 43, 'drives': [['BAY 1', 32]], 'storage': [[['1TB', 'NVME', 'private'], 43]]}},
            'identity': {'valid': True, 'at': 100, 'interval': 300,
                         'data': {'cpu_model': 'CPU', 'pve_version': 'legacy'}},
        }}
        data = shared.decode_snapshot(record, now=100, boot='test')
        self.assertTrue(data['freshness']['valid'])
        self.assertEqual(data['cpu'], 48)
        self.assertEqual(data['cpu_model'], 'CPU')
        self.assertNotIn('storage_models', data)
        self.assertNotIn('fan_basis', data)
        self.assertNotIn('nvme', data)
        self.assertNotIn('drives', data)
        self.assertEqual(data['storage'][0][1], 43)

    def test_decimal_device_size_labels_preserve_existing_rounding(self):
        from r1_host_sampling import _format_size
        for value, expected in ((0, '--'), (500, '500GB'), (999, '999GB'),
                                (1000, '1TB'), (1920, '2TB'), (4000, '4TB')):
            with self.subTest(value=value):
                self.assertEqual(_format_size(value), expected)


if __name__ == "__main__":
    unittest.main()
