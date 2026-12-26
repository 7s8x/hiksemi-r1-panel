import unittest
from unittest.mock import Mock
from r1_history import History


def window(a,b):
    return [dict(t=t,n=[1]*7,avg=[1]*7,peak=[2]*7) for t in range(a,b,60)], None


class HistoryTest(unittest.TestCase):
    def test_rollover(self):
        path = Mock()
        path.read_text.side_effect = FileNotFoundError
        reader = Mock(side_effect=window)
        h = History(path,Mock(),reader)
        self.assertEqual(len(h.get(0,90010)['rows']),1440)
        self.assertEqual(h.get(90000,90055)['rows'],[])
        self.assertEqual(reader.call_count,1)
        self.assertEqual(len(h.get(90000,90070)['rows']),3)
        reader.assert_called_with(89880,90060)
        reader.side_effect = OSError
        stale = h.get(0,90130)
        self.assertTrue(stale['error'])
        self.assertEqual(stale['end'],90060)
        self.assertEqual(len(stale['rows']),1440)

    def test_wait_for_thermal_write(self):
        path = Mock()
        path.read_text.side_effect = FileNotFoundError
        h = History(path, Mock(), window)
        for second in (5, 8, 9):
            self.assertEqual(h.get(0, 90000 + second)['end'], 89940)
        self.assertEqual(h.get(0, 90010)['end'], 90000)

    def test_thermal_overlap_on_journal_failure_and_recovery(self):
        from unittest.mock import patch
        from subprocess import TimeoutExpired
        import json
        path = Mock()
        rows, _ = window(3600, 90000)
        rows[-2]['thermal'] = {'count': 2, 'ms': 20}
        rows[-1]['thermal'] = {'count': 0, 'ms': 0}
        path.read_text.return_value = json.dumps(dict(rows=rows, end=90000))
        save = Mock()
        h = History(path, save)
        outputs = ['[]', '', TimeoutExpired('journalctl', 6),
                   '[]', '', 'r1_thermal_v1 90000 3 42\n']
        with patch('r1_history.subprocess.check_output', side_effect=outputs), \
             patch('r1_history.read_snapshot', return_value={'freshness': {'valid': False}}):
            delta = h.get(90000, 90070)['rows']
            self.assertEqual([r.get('thermal') for r in delta],
                             [rows[-2]['thermal'], rows[-1]['thermal'], None])
            self.assertEqual(delta[0]['n'], [0]*7)
            self.assertEqual(save.call_args.args[1]['rows'][-3], delta[0])
            latest = h.get(0, 90130)['rows']
            self.assertEqual([r.get('thermal') for r in latest[-4:]],
                             [rows[-2]['thermal'], rows[-1]['thermal'],
                              {'count': 3, 'ms': 42}, None])
