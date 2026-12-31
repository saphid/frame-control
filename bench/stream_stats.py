"""Compare Stats.input + Stats.add in two source trees using only synthetic data.

python3 -B bench/stream_stats.py BEFORE_DIRECTORY AFTER_DIRECTORY
Outputs paired CPU and wall samples in microseconds per update. Setup is untimed.
"""
import importlib.util
import json
from pathlib import Path
import statistics
import sys
import time


def load(root):
    path = Path(root) / 'ui/frame_stream_stats.py'
    spec = importlib.util.spec_from_file_location('stream_stats', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.Stats


def sample(stats_class, case, history, incoming):
    cold = case == 'first'
    # Batch independent first updates so the input history stays at the
    # advertised starting size even when inserting four inputs per frame.
    count = 64 if cold else 1
    frames = 1 if cold else 5000
    now = 100
    sessions = [stats_class(lambda: now) for _ in range(count)]
    for stats in sessions:
        if not cold:
            for _ in range(4096):
                stats.add(cap=now)
        for i in range(history):
            stats.input(dict(i=i+1, t='m', tv=now))
        if history and case != 'late':
            stats.add(cap=now)
    cpu = time.process_time_ns()
    wall = time.perf_counter_ns()
    for stats in sessions:
        for i in range(frames):
            now += 11111
            for j in range(incoming):
                event = history - j if case == 'reuse' else history + i*incoming + j + 1
                stats.input(dict(i=event, t='m', tv=now))
            record = stats.add(k=1, w=1920, h=1080, cap=0 if case == 'late' else now,
                               b=100000, snd=now)
    wall = time.perf_counter_ns() - wall
    cpu = time.process_time_ns() - cpu
    expected = history if case == 'reuse' else history + frames * incoming
    assert record['echo'] == (expected if incoming else 0)
    if case == 'late':
        assert stats.add(cap=now)['echo'] == history
    return [round(ns / (1000 * count * frames), 3) for ns in (cpu, wall)]


def compare(before, after):
    cases = [('first', n, m) for n in (0, 64, 512) for m in (0, 1, 4)]
    cases += [('warm', n, 0) for n in (0, 64, 512)]
    cases += [('warm', 512, 1), ('warm', 512, 4), ('late', 512, 0),
              ('reuse', 512, 1), ('reuse', 512, 4)]
    for case, history, incoming in cases:
        results = {'before': [], 'after': []}
        versions = [('before', before), ('after', after)]
        for _ in range(6):
            for label, cls in versions:
                results[label].append(sample(cls, case, history, incoming))
            versions.reverse()
        medians = {k: list(map(statistics.median, zip(*rows))) for k, rows in results.items()}
        print(json.dumps(dict(case=case, history=history, incoming=incoming,
                              median_us=medians, samples_us=results)), flush=True)


if __name__ == '__main__':
    compare(load(sys.argv[1]), load(sys.argv[2]))
