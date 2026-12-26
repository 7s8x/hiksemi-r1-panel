import unittest
from unittest.mock import patch, Mock
from subprocess import TimeoutExpired
from r1_thermal import MinuteRecorder, UnstableCount, attach, read_package
from r1_history import History


class ThermalTest(unittest.TestCase):
    def test_restart_gap_reset_and_clock(self):
        for t,m,b,n,d in [(120,120,'a',5,50),(60,60,'b',5,50),
                          (60,60,'a',1,45),(60,60,'a',9,1),(60,54,'a',5,50)]:
            r = MinuteRecorder('a')
            self.assertIsNone(r.observe(0,0,'a',2,40))
            self.assertIsNone(r.observe(t,m,b,n,d))
            self.assertEqual(r.observe(t+60,m+60,b,n+1,d+2),f'r1_thermal_v1 {t} 1 2')

    def test_unstable(self):
        with patch('pathlib.Path.read_text',side_effect=['10','40','11']):
            with self.assertRaises(ValueError):
                read_package()

    def drive(self, reader, times):
        recorder = MinuteRecorder('a', reader)
        with patch('builtins.print') as emit:
            for t in times:
                with patch('r1_thermal.time.time', return_value=t), patch('r1_thermal.time.monotonic', return_value=t):
                    recorder.tick()
        lines = [c.args[0] for c in emit.call_args_list]
        return ([s for s in lines if s.startswith('r1_thermal_v1 ')],
                [s for s in lines if s.startswith('r1_thermal_diag ')])

    def test_tick_without_web(self):
        reader = Mock(side_effect=[(1,2),(3,6),OSError(),OSError(),(5,8),(5,8)])
        rows, diag = self.drive(reader, range(1,300,5))
        self.assertEqual(reader.call_count, 6)
        self.assertEqual(rows, ['r1_thermal_v1 0 2 4', 'r1_thermal_v1 180 0 0'])
        self.assertIn('reason=abandoned', diag[-1])

    def test_normal_one_group_each_minute(self):
        reader = Mock(return_value=(42, 100))
        rows, diag = self.drive(reader, range(0, 180, 5))
        self.assertEqual(reader.call_count, 3)
        self.assertEqual(rows, ['r1_thermal_v1 0 0 0', 'r1_thermal_v1 60 0 0'])
        self.assertEqual(diag, [])

    def test_immediate_retry_rereads_all_files(self):
        values = ['0','0','0', '1800','6000','1801', '1802','6007','1802']
        with patch('pathlib.Path.read_text', side_effect=values) as read:
            rows, diag = self.drive(read_package, [0,60,65])
        self.assertEqual(read.call_count, 9)
        self.assertEqual(rows, ['r1_thermal_v1 0 1802 6007'])
        self.assertIn('reason=unstable', diag[0])
        self.assertIn('reason=recovered attempts=2 offset_ms=0', diag[-1])

    def test_retry_keeps_both_adjacent_deltas(self):
        for errors in ([OSError('private detail')], [UnstableCount(), UnstableCount()]):
            reader = Mock(side_effect=[(0,0), *errors, (1950,6500), (3600,12000)])
            rows, diag = self.drive(reader, [0,60,65,68,120])
            self.assertEqual(rows, ['r1_thermal_v1 0 1950 6500', 'r1_thermal_v1 60 1650 5500'])
            self.assertEqual(reader.call_count, 3 + len(errors))
            self.assertIn('reason=recovered', diag[-1])
            self.assertIn('offset_ms=5000', diag[-1])
            self.assertNotIn('private detail', str(diag))

    def test_retries_bounded_and_gap_not_bridged(self):
        reader = Mock(side_effect=[(0,0), UnstableCount(), UnstableCount(), UnstableCount(),
                                   (3600,12000), (5400,18000)])
        rows, diag = self.drive(reader, [0,60,61,62,65,68,120,180])
        self.assertEqual(reader.call_count, 6)
        self.assertEqual(rows, ['r1_thermal_v1 120 1800 6000'])
        self.assertIn('reason=abandoned attempts=3', diag[-1])

    def test_retry_deadline(self):
        for at, valid in [(68, True), (68.001, False)]:
            reader = Mock(side_effect=[(0,0), OSError(), (100,200)])
            rows, diag = self.drive(reader, [0,63,at,69])
            self.assertEqual(rows, ['r1_thermal_v1 0 100 200'] if valid else [])
            self.assertEqual(reader.call_count, 3 if valid else 2)
            self.assertIn('recovered' if valid else 'window_expired', diag[-1])

    def test_late_completion_and_missed_window(self):
        def slow_read():
            clock.return_value = 68.1
            return (10, 20)

        r = MinuteRecorder('a', Mock(side_effect=slow_read))
        with patch('r1_thermal.time.time') as clock, patch('builtins.print') as emit:
            for t in (67, 69, 129):
                clock.return_value = t
                r.tick()
        self.assertIsNone(r.last)
        self.assertEqual(r.reader.call_count, 1)
        self.assertIn('window_expired', emit.call_args_list[0].args[0])
        self.assertIn('window_missed', emit.call_args_list[1].args[0])

    def test_no_bridge_after_pending_retry_skips_minute(self):
        reader = Mock(side_effect=[(10,20), OSError(), (11,22), (12,25)])
        rows, diag = self.drive(reader, [0,60,120,180])
        self.assertEqual(rows, ['r1_thermal_v1 120 1 3'])
        self.assertIn('minute=60 reason=window_expired', diag[-1])

    def test_retry_does_not_hide_counter_reset(self):
        reader = Mock(side_effect=[(10,20), OSError(), (1,2), (4,6)])
        rows, diag = self.drive(reader, [0,60,65,120])
        self.assertEqual(rows, ['r1_thermal_v1 60 3 4'])
        self.assertTrue(any('reason=counter_reset' in line for line in diag))

    def test_invalid_counter_no_retry(self):
        with patch('pathlib.Path.read_text', side_effect=['-1','10']) as read:
            rows, diag = self.drive(read_package, [0,5])
        self.assertEqual(read.call_count, 2)
        self.assertEqual(rows, [])
        self.assertIn('reason=invalid', diag[0])

    def test_output_failure_does_not_retry_or_discard_sample(self):
        reader = Mock(side_effect=[(1,2),(3,6),(4,9)])
        r = MinuteRecorder('a', reader)
        with patch('builtins.print', side_effect=[OSError(), None, None]) as emit:
            for t in (0,60,65,120):
                with patch('r1_thermal.time.time', return_value=t), patch('r1_thermal.time.monotonic', return_value=t):
                    r.tick()
        self.assertEqual(reader.call_count, 3)
        self.assertIn('write_failed', emit.call_args_list[1].args[0])
        self.assertEqual(emit.call_args_list[-1].args[0], 'r1_thermal_v1 60 1 3')

    def test_journal(self):
        rows = [{'t':i*60} for i in range(5)]
        rows[0]['thermal'] = {'count': 0, 'ms': 0}
        rows[2]['thermal'] = {'count': 1, 'ms': 2}
        lines = ['0 1 2','0 1 2','60 0 0','120 1 2','120 2 2','180 -1 3','241 1 1','300 2 5']
        with patch('subprocess.check_output',return_value=''.join('r1_thermal_v1 '+v+'\n' for v in lines)):
            attach(rows,0,300)
        self.assertEqual([r.get('thermal') for r in rows],[{'count':1,'ms':2},{'count':0,'ms':0},None,None,None])

    def test_journal_unavailable(self):
        rows = [{'t':0}]
        with patch('subprocess.check_output',side_effect=TimeoutExpired('journalctl',6)):
            attach(rows,0,60)
        self.assertEqual(rows,[{'t':0}])

    def test_cache(self):
        rows = [dict(t=t,n=[1]*7,avg=[1]*7,peak=[1]*7) for t in range(0,86400,60)]
        History.validate(rows,86400)
        rows[-1]['thermal'] = {'count':0,'ms':0}
        History.validate(rows,86400)
        for invalid in [True, -1, 1.5, None]:
            rows[-1]['thermal']['count'] = invalid
            with self.assertRaises(ValueError):
                History.validate(rows,86400)
