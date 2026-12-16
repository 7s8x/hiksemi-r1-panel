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
        self.assertEqual(len(h.get(0,90005)['rows']),1440)
        self.assertEqual(h.get(90000,90055)['rows'],[])
        self.assertEqual(reader.call_count,1)
        self.assertEqual(len(h.get(90000,90065)['rows']),3)
        reader.assert_called_with(89880,90060)
        reader.side_effect = OSError
        stale = h.get(0,90125)
        self.assertTrue(stale['error'])
        self.assertEqual(stale['end'],90060)
        self.assertEqual(len(stale['rows']),1440)
