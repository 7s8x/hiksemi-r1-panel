"""Content-based physical redraw decisions; no device access in this module."""
import time

from r1_svg_painter import paint_svg
import r1_theme
import r1_memory_display
from r1_web_views import information_values, fan_values, render_values, view_template


class DisplayRefresh:
    def __init__(self):
        self._shown = self._inputs = None

    def refresh(self, painter, data, view, blit, *, force=False, metrics=None):
        started = time.monotonic_ns() if metrics else 0
        ok = False
        try:
            parts = view_template(view)
            theme = r1_theme.load_theme()
            if view == 'fans':
                values = fan_values(data)
            else:
                values = information_values({**data, **r1_memory_display.override()})
            freshness = data.get('freshness') or {}
            status = (freshness.get('valid'), tuple(sorted((freshness.get('groups') or {}).items())))
            # Compare the exact strings substituted in the template, including RGB.
            inputs = view, theme, parts, status, tuple(str(values[k]) for k in parts[1])
            if not force and inputs == self._inputs:
                key = self._shown
            else:
                svg = render_values(view, values, theme, parts=parts)
                key = view, svg, status
            ok = True
        finally:
            if metrics:
                metrics.record('prepare', time.monotonic_ns() - started, ok)
        if not force and key == self._shown:
            self._inputs = inputs
            if metrics:
                metrics.cache_hit()
            return False
        started = time.monotonic_ns() if metrics else 0
        ok = False
        try:
            paint_svg(painter, svg)
            ok = True
        finally:
            if metrics:
                metrics.record('render', time.monotonic_ns() - started, ok)
        self._shown = self._inputs = None  # A partial write invalidates the prior frame.
        blit()
        # Do not accept the new cache key until both rasterization and write succeed.
        self._shown, self._inputs = key, inputs
        return True
