"""Exercise real touch-loop command routing using only mocked device operations."""
from contextlib import ExitStack
import copy
import json
import unittest
from unittest.mock import Mock, patch

import r1_panel_repository as panel


class TouchRefreshFlowTests(unittest.TestCase):
    def test_page_off_and_console_returns_force_refresh_without_real_devices(self):
        self.exercise_pages(cache_hit=False)

    def test_cache_hit_still_hides_cursor_without_another_snapshot_read(self):
        self.exercise_pages(cache_hit=True)

    def test_missing_touch_does_not_block_dashboard_or_commands(self):
        self.exercise_pages(cache_hit=False, missing=True)

    def exercise_pages(self, *, cache_hit, missing=False):
        pages = iter(('fans', 'console', 'off', 'panel', 'console', 'panel'))
        commands = [{'action': 'page', 'value': page} for page in pages]
        if cache_hit:
            commands.insert(0, {'action': 'brightness', 'value': 55})
        position = 0
        connection = Mock()
        context = Mock()
        context.__enter__ = Mock(return_value=connection)
        context.__exit__ = Mock(return_value=False)
        listener = Mock()
        listener.accept.return_value = (context, None)
        def receive(_limit):
            nonlocal position
            command = commands[position]
            position += 1
            return json.dumps(command).encode()
        context.recv.side_effect = receive
        selections = 0
        def select(*args):
            nonlocal selections
            selections += 1
            if selections > len(commands) + 2:
                raise AssertionError("mock command loop failed to advance")
            if position == len(commands):
                panel.STOP = True
                return [], [], []
            return [listener], [], []
        class DevicePath:
            def __truediv__(self, name): return self
            def write_text(self, value): pass
        reader, painter, display = Mock(), Mock(), Mock()
        reader.latest.side_effect = lambda: (copy.deepcopy({'freshness': {'valid': True}}), 1)
        painter.pixels.return_value = (b'pixels', 4)
        events = []
        results = iter([True, False, True, True, True] if cache_hit else [True] * 4)
        def refresh(*args, **kwargs):
            result = next(results)
            if result:
                args[3]()
            events.append(('refresh', result))
            return result
        display.refresh.side_effect = refresh
        mapping = Mock()
        mapping.__enter__ = Mock(return_value=None)
        mapping.__exit__ = Mock(return_value=False)
        with ExitStack() as stack:
            changes = [
                patch.object(panel, 'STOP', False),
                patch.object(panel, 'Path', return_value=DevicePath()),
                patch.object(panel, 'read_text', return_value='100'),
                patch.object(panel, 'touchscreen_path', return_value='/mock/touch', side_effect=RuntimeError('missing') if missing else None),
                patch.object(panel.os, 'open', side_effect=[10, 11]),
                patch.object(panel.os, 'close'),
                patch.object(panel, 'open_control', return_value=listener),
                patch.object(panel, 'SharedReader', return_value=reader),
                patch.object(panel, 'DisplayRefresh', return_value=display),
                patch.object(panel, 'framebuffer_info', return_value=1504),
                patch.object(panel.mmap, 'mmap', return_value=mapping),
                patch.object(panel, 'write_frame'),
                patch.object(panel, 'switch_vt'),
                patch.object(panel, 'set_tty2_cursor'),
                patch.object(panel, 'publish_state'),
                patch.object(panel, 'rgb_status', return_value=False),
                patch.object(panel, 'control_status', return_value={'live': False}),
                patch.object(panel.select, 'select', side_effect=select),
                patch.object(panel.time, 'sleep'),
            ]
            mocks = [stack.enter_context(change) for change in changes]
            hide_cursor = mocks[13]
            hide_cursor.side_effect = lambda visible: events.append(('cursor', visible))
            panel.run_touch(painter, initial_view='panel')
        ids = [c.kwargs['frame_id'] for c in mocks[14].call_args_list]
        self.assertEqual(len({v.split('-')[0] for v in ids}), 1)
        self.assertEqual([int(v.split('-')[1]) for v in ids],
                         [1, 1, 2, 2, 3, 5, 5, 7] if cache_hit else [1, 2, 2, 3, 5, 5, 7])
        calls = display.refresh.call_args_list
        self.assertEqual([call.args[2] for call in calls],
                         ['panel', 'panel', 'fans', 'panel', 'panel'] if cache_hit else ['panel', 'fans', 'panel', 'panel'])
        self.assertEqual([call.kwargs['force'] for call in calls],
                         [False, False, True, True, True] if cache_hit else [False, True, True, True])
        # Startup/VT transitions also hide the cursor; verify each refresh itself.
        for index, event in enumerate(events):
            if event[0] == 'refresh':
                self.assertEqual(events[index + 1], ('cursor', False))
        if cache_hit:
            self.assertIn(('refresh', False), events)
        self.assertEqual(reader.latest.call_count, len(calls))
        reader.stop.assert_called_once()


    def discover(self, devices):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        with TemporaryDirectory() as folder:
            paths = []
            for event, name, ev, key, axes in devices:
                device = Path(folder) / event / 'device'
                (device / 'capabilities').mkdir(parents=True)
                (device / 'name').write_text(name)
                for field, value in [('ev', ev), ('key', key), ('abs', axes)]:
                    if value is not None:
                        (device / 'capabilities' / field).write_text(value)
                paths.append(str(device.parent))
            with patch.object(panel.glob, 'glob', return_value=paths):
                return panel.touchscreen_path()

    def touch(self, event='event9', axes='3', key=None):
        # BTN_TOUCH is bit 330, not a low-word mouse button.
        bits = panel.struct.calcsize('L') * 8
        words = ['0'] * (330 // bits + 1)
        words[0] = format(1 << (330 % bits), 'x')
        return (event, 'CST0836:00 0911:5288', 'b', key or ' '.join(words), axes)

    def test_touchscreen_skips_same_name_mouse_in_either_order(self):
        mouse = ('event3', 'CST0836:00 0911:5288', '17', '30000 0 0 0 0', '0')
        for devices in ([mouse, self.touch('event4')], [self.touch('event4'), mouse]):
            self.assertEqual(self.discover(devices), '/dev/input/event4')

    def test_touchscreen_discovery_uses_capabilities_not_event_number(self):
        other = ('event2', 'other input', 'b', '0', '3')
        self.assertEqual(self.discover([other, self.touch()]), '/dev/input/event9')

    def test_touchscreen_accepts_multitouch_position_pair(self):
        self.assertEqual(self.discover([self.touch(axes=format(3 << 0x35, 'x'))]), '/dev/input/event9')

    def test_touchscreen_discovery_rejects_missing_matching_device(self):
        with self.assertRaisesRegex(RuntimeError, 'touchscreen was not found'):
            self.discover([])

    def test_touchscreen_rejects_missing_or_malformed_capabilities(self):
        for axes in (None, '', 'not-hex', '-1', '1' + '0' * (panel.struct.calcsize('L') * 2)):
            with self.subTest(axes=axes), self.assertRaisesRegex(RuntimeError, 'touchscreen was not found'):
                self.discover([self.touch(axes=axes)])

    def test_touchscreen_rejects_multiple_capable_devices(self):
        with self.assertRaisesRegex(RuntimeError, 'touchscreen is ambiguous'):
            self.discover([self.touch('event4'), self.touch('event9')])

    def test_touchscreen_rejects_absolute_device_without_touch_button(self):
        with self.assertRaisesRegex(RuntimeError, 'touchscreen was not found'):
            self.discover([self.touch(key='1')])

    def test_touchscreen_rejects_incomplete_position_pair(self):
        for axes in ('1', format(1 << 0x35, 'x')):
            with self.subTest(axes=axes), self.assertRaisesRegex(RuntimeError, 'touchscreen was not found'):
                self.discover([self.touch(axes=axes)])


class ReconnectTests(unittest.TestCase):
    def test_failure_is_rate_limited_and_socket_always_polled(self):
        channel = panel.TouchChannel()
        with (patch.object(panel.time, 'monotonic', return_value=0) as clock,
              patch.object(panel, 'touchscreen_path', side_effect=[RuntimeError('missing'), RuntimeError('ambiguous'), 'event7', 'event7']) as find,
              patch.object(panel.os, 'open', return_value=17) as opened,
              patch.object(panel.select, 'select', return_value=([9], [], [])) as poll):
            for tick in (0, .5, 1, 1.9, 2, 3):
                clock.return_value = tick
                self.assertEqual(channel.wait(9, 1), [9])
                self.assertEqual(poll.call_args.args[0], [9])
                self.assertGreater(poll.call_args.args[-1], 0)
            self.assertEqual(find.call_count, 2)
            opened.assert_not_called()
            clock.return_value = 4
            channel.wait(9, 1)
            self.assertEqual(poll.call_args.args[0], [17, 9])
            self.assertIsNone(channel.lost_at)

    def test_disconnect_while_held_then_renumbered(self):
        event = lambda k, c, v: panel.struct.pack('llHHi', 0, 0, k, c, v)
        sync = event(0, 0, 0)
        down = event(3, 0, 80) + event(3, 1, 622) + event(1, 330, 1) + sync
        up = event(1, 330, 0) + sync
        for failure in (b'', OSError(19, 'gone')):
            channel = panel.TouchChannel()
            with (patch.object(panel.time, 'monotonic', return_value=0) as clock,
                  patch.object(panel, 'touchscreen_path', side_effect=['event4']*2+['event8']*2),
                  patch.object(panel.os, 'open', side_effect=[12, 15]),
                  patch.object(panel.os, 'close') as close,
                  patch.object(panel.os, 'read', side_effect=[down+b'x', failure, up, down+up]),
                  patch.object(panel.select, 'select', return_value=([], [], []))):
                channel.wait(9, 1)
                self.assertEqual(channel.read(), [])
                self.assertEqual(channel.read(), [])
                close.assert_called_once_with(12)
                clock.return_value = 2
                channel.wait(9, 1)
                self.assertEqual(channel.fd, 15)
                self.assertEqual(channel.read(), [])
                self.assertEqual(channel.read(), [('tap', (80, 622))])

    def test_wait_failure_preserves_listener_and_discards_input(self):
        channel = panel.TouchChannel()
        channel.fd = 17
        with (patch.object(panel.select, 'select', side_effect=[OSError(9, 'bad fd'), ([9], [], [])]),
              patch.object(panel.os, 'close') as close):
            self.assertEqual(channel.wait(9, 1), [9])
            close.assert_called_once_with(17)
            self.assertIsNone(channel.fd)

    def test_discovery_change_closes_new_fd(self):
        channel = panel.TouchChannel()
        with (patch.object(panel, 'touchscreen_path', side_effect=['event3','event4']),
              patch.object(panel.os, 'open', return_value=11),
              patch.object(panel.os, 'close') as close,
              patch.object(panel.select, 'select', return_value=([], [], []))):
            channel.wait(9, 1)
            close.assert_called_once_with(11)
            self.assertIsNone(channel.fd)

    def test_would_block_keeps_contact(self):
        channel = panel.TouchChannel()
        channel.fd = 17
        with patch.object(panel.os, 'read', side_effect=BlockingIOError):
            self.assertEqual(channel.read(), [])
            self.assertEqual(channel.fd, 17)
