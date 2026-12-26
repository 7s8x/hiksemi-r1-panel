"""Minute deltas from one package counter. No PWM or fan control access."""
from pathlib import Path
import re
import subprocess
import sys
import time

BASE = Path('/sys/devices/system/cpu/cpu0/thermal_throttle')
PREFIX = 'r1_thermal_v1 '
WINDOW = 8
LINE = re.compile(r'r1_thermal_v1 ([0-9]{1,12}) ([0-9]{1,20}) ([0-9]{1,20})')


class UnstableCount(ValueError):
    """The package counter changed during a multi-file read."""


def read_package():
    def read(name):
        return int((BASE / ('package_throttle_' + name)).read_text())
    count = read('count')
    ms = read('total_time_ms')
    if count < 0 or ms < 0:
        raise ValueError('invalid package counters')
    if count != read('count'):
        raise UnstableCount('unstable package counters')
    return count, ms


class MinuteRecorder:
    def __init__(self, boot, reader=read_package):
        self.boot = boot
        self.reader = reader
        self.last = None
        self.minute = None
        self.attempts = 0
        self.closed = False

    def diagnostic(self, reason, now):
        if self.minute is None:
            return
        try:
            print(f'r1_thermal_diag minute={self.minute} reason={reason} '
                  f'attempts={self.attempts} offset_ms={round((now-self.minute)*1000)}',
                  file=sys.stderr, flush=True)
        except (OSError, ValueError):
            pass  # A broken journal stream must not stop fast collection.

    def expire(self, now):
        self.diagnostic('window_expired' if self.attempts else 'window_missed', now)
        self.closed = True
        self.last = None

    def tick(self):
        now = time.time()
        minute = int(now) // 60 * 60
        if minute != self.minute:
            if self.minute is None and now - minute > WINDOW:
                return  # Started after this boundary.
            if self.minute is not None and not self.closed:
                self.expire(now)
            self.minute = minute
            self.attempts = 0
            self.closed = False
        if self.closed:
            return
        # Only the first torn read gets an immediate retry. Otherwise yield
        # to the fast loop and allow just one more tick within this window.
        deferred = self.attempts > 0
        for _ in range(1 if deferred else 2):
            now = time.time()
            if not 0 <= now - minute <= WINDOW:
                self.expire(now)
                return
            self.attempts += 1
            try:
                n, ms = self.reader()
            except UnstableCount:
                reason = 'unstable'
            except OSError:
                reason = 'io'
            except ValueError:
                reason = 'invalid'
            else:
                break
            now = time.time()
            self.diagnostic(reason, now)
            if reason == 'unstable' and self.attempts == 1:
                continue
            if deferred or reason == 'invalid':
                self.closed = True
                self.last = None
                self.diagnostic('abandoned', now)
            return

        now = time.time()
        if not 0 <= now - minute <= WINDOW:
            self.expire(now)
            return
        self.closed = True
        entry = self.observe(now, time.monotonic(), self.boot, n, ms)
        if self.attempts > 1:
            self.diagnostic('recovered', now)
        if entry:
            try:
                print(entry, flush=True)
            except (OSError, ValueError):
                self.diagnostic('write_failed', now)

    def observe(self, now, mono, boot, count, ms):
        minute = int(now) // 60 * 60
        prev = self.last
        if prev and prev[0] == minute:
            return None
        self.last = minute, now, mono, boot, count, ms
        if not prev:
            return None
        t, wall, clock, old_boot, n, duration = prev
        elapsed = mono - clock
        if boot != old_boot or minute != t + 60:
            self.diagnostic('discontinuity', now)
            return None
        if not 52 <= elapsed <= 68 or abs(now - wall - elapsed) > 1:
            self.diagnostic('clock', now)
            return None
        if count < n or ms < duration:
            self.diagnostic('counter_reset', now)
            return None
        return f'{PREFIX}{t} {count-n} {ms-duration}'


def attach(rows, start, end):
    # The collector emits each completed minute just after the next boundary.
    try:
        output = subprocess.check_output([
            'journalctl', '-q', '--no-pager', '-u', 'r1-collector.service',
            '-o', 'cat', '--grep=^r1_thermal_v1 ', '--since', f'@{start}',
            '--until', f'@{end+10}'], text=True, timeout=6)
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return
    minutes = {}
    for line in output.splitlines():
        match = LINE.fullmatch(line)
        if not match:
            continue
        t, n, ms = map(int, match.groups())
        if start <= t < end and t % 60 == 0:
            value = {'count': n, 'ms': ms}
            if minutes.get(t, value) != value:
                value = None
            minutes[t] = value
    for row in rows:
        t = row['t']
        if t not in minutes:
            continue
        if minutes[t] is None:
            # Conflicting records invalidate even a previously cached value.
            row.pop('thermal', None)
        else:
            row['thermal'] = minutes[t]
