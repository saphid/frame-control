"""Measure Android custom artwork reload with a local child and synthetic PNGs.

Run python3 -B bench/custom_art_reload.py CHECKOUT for each version.
Wall time includes child startup, pipes and decoding. Linux child peak RSS
includes the interpreter and is sampled in separate runs. Setup is untimed.
"""
import argparse
import json
import random
import statistics
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from unittest.mock import patch


def png(width, height, noisy_rows, seed):
    rng = random.Random(seed)
    rows = b''.join(b'\0' + rng.randbytes(3 * width) for _ in range(noisy_rows))
    rows += bytes((height - noisy_rows) * (1 + 3 * width))
    header = struct.pack('>IIBBBBB', width, height, 8, 2, 0, 0, 0)
    return art.PNG + art.chunk(b'IHDR', header) + art.chunk(b'IDAT', zlib.compress(rows, 1)) + art.chunk(b'IEND', b'')


def fixture(root, case):
    custom = {'icon': png(64, 64, 64, 1)}
    sources = {}
    if case == 'ordinary':
        sources.update(banner=png(1024, 500, 65, 2), screenshot=png(1280, 720, 140, 3))
    elif case == 'large':
        sources.update(banner=png(1024, 500, 500, 2), screenshot=png(2048, 1536, 1536, 3))
    elif case == 'stress':
        sources.update(banner=png(3200, 1200, 1200, 2), screenshot=png(1920, 1920, 1920, 3))
        for seed, (slot, (w, h)) in enumerate(art.SLOTS.items(), 4):
            if slot not in custom:
                sources[slot] = png(w, h, min(h, 1024), seed)
    else:
        custom.update(grid=png(600, 900, 140, 4), logo=png(1280, 480, 50, 5),
                      wide=png(920, 430, 100, 6), hero=png(1920, 620, 100, 7))

    artwork = root / 'artwork'
    (artwork / 'custom').mkdir(parents=True)
    paths = {}
    for slot, data in {**sources, **custom}.items():
        assert len(data) <= art.MAX_IMAGE
        path = artwork / (f'custom/{slot}.png' if slot in custom else f'source-{slot}.png')
        path.write_bytes(data)
        paths[slot] = str(path)
    plan = dict(label='Demo', images=paths, custom=sorted(custom))
    (artwork / 'input.json').write_text(json.dumps(plan), encoding='utf-8')
    return custom, sum(map(len, sources.values()))


def bench(root, case, samples):
    custom, source_bytes = fixture(root, case)
    wall_ms, peak_mib = [], []

    def transport(command, *, input, timeout):
        assert command == 'python3 -'
        if measure_peak:
            input += """
import sys
with open('/proc/self/status') as status:
    print(next(line.split()[1] for line in status if line.startswith('VmHWM:')), file=sys.stderr)
"""
        child = subprocess.run([sys.executable, '-B', '-'], cwd=root, input=input, text=True,
                               capture_output=True, timeout=timeout, check=True)
        if measure_peak:
            peak_mib.append(int(child.stderr) / 1024)
        return child.stdout

    with patch.object(android, 'ssh', transport):
        for measure_peak in (False, True):
            if measure_peak and not Path('/proc/self/status').is_file():
                continue
            for _ in range(samples):
                start = time.perf_counter_ns()
                decoded = android._read_custom_art('.')
                if not measure_peak:
                    wall_ms.append((time.perf_counter_ns() - start) / 1e6)
                assert decoded == custom

    print(json.dumps(dict(case=case, automatic_bytes=source_bytes, custom_bytes=sum(map(len, custom.values())),
                          median_wall_ms=statistics.median(wall_ms), wall_ms=wall_ms,
                          median_child_peak_mib=statistics.median(peak_mib) if peak_mib else None,
                          child_peak_mib=peak_mib)), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('checkout', type=Path)
    parser.add_argument('--samples', type=int, default=6)
    args = parser.parse_args()
    sys.path[:0] = [str(args.checkout.resolve() / folder) for folder in ('tests', 'ui')]
    import sandbox  # isolate home and application data
    import frame_android as android
    import frame_artwork as art

    for case in ('ordinary', 'large', 'stress', 'all-custom'):
        with tempfile.TemporaryDirectory() as folder:
            bench(Path(folder).resolve(), case, args.samples)
