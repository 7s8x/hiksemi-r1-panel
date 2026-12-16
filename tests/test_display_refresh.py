"""Visible-content invalidation without any physical framebuffer access."""
import contextlib
import io
import unittest
from unittest.mock import Mock, patch

from r1_display_refresh import DisplayRefresh
from r1_panel_metrics import MinuteMetrics


class DisplayRefreshTests(unittest.TestCase):
    def setUp(self):
        self.refresh = DisplayRefresh()
        self.data = {'clock': '12:34', 'cpu': 51, 'cpu_usage': 20,
                     'control': {'live': True, 'mode': 'full', 'desired': 'full', 'remaining': 30},
                     'rgb': True, 'freshness': {'valid': True, 'groups': {'fast': True}}}

    def test_equal_visible_content_skips_write_but_force_redraws(self):
        blit = Mock()
        with patch('r1_display_refresh.paint_svg') as paint:
            self.assertTrue(self.refresh.refresh(None, self.data, 'panel', blit))
            self.assertFalse(self.refresh.refresh(None, self.data, 'panel', blit))
            self.assertTrue(self.refresh.refresh(None, self.data, 'panel', blit, force=True))
        self.assertEqual(paint.call_count, 2)
        self.assertEqual(blit.call_count, 2)

    def test_clock_theme_page_validity_and_control_changes_invalidate(self):
        with patch('r1_display_refresh.paint_svg'), patch('r1_theme.load_theme', return_value='mocha'):
            for key, value in [('clock', '12:35'), ('cpu', 52), ('freshness', {'valid': False})]:
                self.refresh.refresh(None, self.data, 'panel', lambda: None)
                self.data[key] = value
                self.assertTrue(self.refresh.refresh(None, self.data, 'panel', lambda: None))
            self.assertTrue(self.refresh.refresh(None, self.data, 'fans', lambda: None))
            self.data['control']['remaining'] = 29
            self.assertTrue(self.refresh.refresh(None, self.data, 'fans', lambda: None))
            self.data['rgb'] = False
            self.assertTrue(self.refresh.refresh(None, self.data, 'fans', lambda: None))
        with patch('r1_display_refresh.paint_svg'), patch('r1_theme.load_theme', return_value='latte'):
            self.assertTrue(self.refresh.refresh(None, self.data, 'fans', lambda: None))

    def test_capture_timestamp_and_age_do_not_force_identical_redraw(self):
        with patch('r1_display_refresh.paint_svg'):
            self.refresh.refresh(None, self.data, 'panel', lambda: None)
            self.data.update(captured_at=200)
            self.data['freshness']['age_seconds'] = 5
            self.assertFalse(self.refresh.refresh(None, self.data, 'panel', lambda: None))

    def test_failed_blit_does_not_cache_unwritten_frame(self):
        with patch('r1_display_refresh.paint_svg'):
            with self.assertRaises(OSError):
                self.refresh.refresh(None, self.data, 'panel', Mock(side_effect=OSError()))
            self.assertTrue(self.refresh.refresh(None, self.data, 'panel', lambda: None))

    def test_cache_metrics_do_not_count_hit_as_render_and_reset(self):
        metrics = MinuteMetrics()
        with patch('r1_display_refresh.paint_svg'), patch('r1_panel_metrics.service_restarts', return_value=0), \
             contextlib.redirect_stdout(io.StringIO()):
            self.refresh.refresh(None, self.data, 'panel', lambda: None, metrics=metrics)
            self.refresh.refresh(None, self.data, 'panel', lambda: None, metrics=metrics)
            first, second = metrics.emit(), metrics.emit()
        self.assertEqual(first['render_cache_hits'], 1)
        self.assertEqual(first['prepare']['count'], 2)
        self.assertEqual(first['render']['count'], 1)
        self.assertEqual(second['render_cache_hits'], 0)

    def test_hit_bypasses_template_expansion_and_force_bypasses_hit(self):
        import r1_web_views as views
        with (patch('r1_display_refresh.paint_svg'),
              patch('r1_display_refresh.render_values', wraps=views.render_values) as render):
            for force in (False, False, True):
                self.refresh.refresh(None, self.data, 'panel', lambda: None, force=force)
            self.assertEqual(render.call_count, 2)

    def test_template_replacement_and_removal_do_not_serve_stale_source(self):
        import tempfile
        from pathlib import Path
        with (tempfile.TemporaryDirectory() as tmp, patch('r1_web_views.ROOT', Path(tmp)),
              patch('r1_display_refresh.paint_svg') as paint):
            path = Path(tmp) / 'r1_web_information_web.svg'
            for label in ('X', 'Y'):
                other = path.with_suffix('.new')
                other.write_text('<svg>'+label+'{{CLOCK}}</svg>')
                other.replace(path)
                with patch('r1_theme.load_theme', return_value='current'):
                    self.assertTrue(self.refresh.refresh(None, self.data, 'panel', lambda: None))
                self.assertIn(label.encode(), paint.call_args.args[1])
            path.rename(other)
            with self.assertRaises(FileNotFoundError):
                self.refresh.refresh(None, self.data, 'panel', lambda: None)

    def test_failed_partial_write_invalidates_previous_screen(self):
        with patch('r1_display_refresh.paint_svg'):
            self.refresh.refresh(None, self.data, 'panel', lambda: None)
            with self.assertRaises(OSError):
                self.refresh.refresh(None, dict(self.data, cpu=80), 'panel', Mock(side_effect=OSError()))
            self.assertTrue(self.refresh.refresh(None, self.data, 'panel', lambda: None))

    def test_rgb_vm_and_validity_independent_of_sequence(self):
        self.data.update(rgb_state=(1,10,20,30), vms=[('VM 100','RUNNING')])
        with patch('r1_display_refresh.paint_svg'):
            for change in ({},dict(rgb_state=(1,11,20,30)),dict(vm_display_names={'VM 100':'A&B'}),
                           dict(freshness={'valid':True,'groups':{'fast':True,'vm':False}})):
                self.data.update(change)
                self.assertTrue(self.refresh.refresh(None,self.data,'fans',lambda:None))
                self.assertFalse(self.refresh.refresh(None,self.data,'fans',lambda:None))
