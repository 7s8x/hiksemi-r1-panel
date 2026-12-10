"""Collector subprocess accounting, activated only in the slow worker."""
from contextvars import ContextVar
from dataclasses import dataclass
import json
import resource
import subprocess
import time


ACTIVE_METRICS = ContextVar("collector_command_metrics", default=None)


@dataclass
class CommandTotals:
    attempts: int = 0
    failures: int = 0
    wall_seconds: float = 0
    wall_max_seconds: float = 0
    cpu_seconds: float = 0
    cpu_samples: int = 0

    def record(self, failed, wall, cpu):
        self.attempts += 1
        self.failures += failed
        self.wall_seconds += wall
        self.wall_max_seconds = max(self.wall_max_seconds, wall)
        if cpu is not None:
            self.cpu_seconds += cpu
            self.cpu_samples += 1

    def report(self):
        return {
            "attempts": self.attempts,
            "failures": self.failures,
            "failure_rate": self.failures / self.attempts,
            "wall_seconds": round(self.wall_seconds, 6),
            "wall_mean_seconds": round(self.wall_seconds / self.attempts, 6),
            "wall_max_seconds": round(self.wall_max_seconds, 6),
            "cpu_seconds": round(self.cpu_seconds, 6) if self.cpu_samples else None,
            "cpu_samples": self.cpu_samples,
        }


class CommandMetrics:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.started = clock()
        self.commands = {}

    def record(self, label, failed, wall, cpu):
        if label not in self.commands:
            self.commands[label] = CommandTotals()
        self.commands[label].record(failed, wall, cpu)

    @property
    def next_report(self):
        return self.started + 300

    def flush(self, *, final=False):
        now = self.clock()
        if not final and now < self.next_report:
            return
        if self.commands:
            report = {
                "window_seconds": round(now - self.started, 3),
                "commands": {label: totals.report() for label, totals in self.commands.items()},
            }
            print("collect_commands=" + json.dumps(report, separators=(",", ":")), flush=True)
            self.commands.clear()
        self.started = now


def _child_cpu():
    try:
        usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    except OSError:
        return None
    return usage.ru_utime + usage.ru_stime


def run_command(label, args, *, timeout):
    options = dict(capture_output=True, text=True, timeout=timeout, check=True)
    metrics = ACTIVE_METRICS.get()
    if metrics is None:
        return subprocess.run(args, **options)

    # Only the collector slow worker starts subprocesses in this process.
    # RUSAGE_CHILDREN is process-wide and includes waited-for descendants.
    started = metrics.clock()
    before = _child_cpu()
    failed = True
    launched = True
    try:
        result = subprocess.run(args, **options)
        failed = False
        return result
    except OSError:
        launched = False
        raise
    finally:
        wall = metrics.clock() - started
        after = _child_cpu() if launched else None
        cpu = after - before if before is not None and after is not None and after >= before else None
        metrics.record(label, failed, wall, cpu)
