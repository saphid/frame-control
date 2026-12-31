"""Compare Live buffering offline: python3 -B bench/live.py CHECKOUT.

Each row starts with a first call, then five warm calls. Real stream handler,
synthetic SSH stdout and HTTP sink. No codec, network or headset required.
"""
import contextlib
import gc
import json
from pathlib import Path
import sys
import threading
import time
import tracemalloc
from unittest.mock import patch
import zlib

root = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(root / 'tests'), str(root / 'ui')]
import sandbox  # noqa: F401 (isolate app state before importing server)
import server


class Source:
    def __init__(self, count, size, fps):
        self.count, self.size, self.fps = count, size, fps
        self.sent = self.crc = 0
        self.closed = False

    def read1(self, limit):
        self.worker = threading.current_thread()
        if self.closed or self.sent == self.count:
            return b''
        if not self.sent:
            self.start = time.perf_counter()
        elif self.fps:
            time.sleep(max(0, self.start + self.sent / self.fps - time.perf_counter()))
        assert self.size <= limit
        data = bytes([self.sent % 251]) * self.size
        self.sent += 1
        self.crc = zlib.crc32(data, self.crc)
        return data

    def close(self):
        self.closed = True


class Channel:
    stdin = None

    def __init__(self, source):
        self.stdout = source
        self._frame_ssh_files = contextlib.ExitStack()

    def poll(self):
        return 0


class Sink:
    def __init__(self, pause, drop, delay):
        self.pause, self.drop, self.delay = pause, drop, delay
        self.headers = False
        self.received = self.crc = 0

    def write(self, data):
        if not self.headers:
            assert data.startswith(b'HTTP/1.0 200') and b'video/h264' in data
            self.headers = True
        else:
            if not self.received and self.pause:
                time.sleep(self.pause)
                if self.drop:
                    raise BrokenPipeError
            if self.delay:
                time.sleep(self.delay)
            self.received += len(data)
            self.crc = zlib.crc32(data, self.crc)
        return len(data)

    def flush(self):
        pass


def run(count, size, fps=0, pause=0, drop=False, delay=0):
    source = Source(count, size, fps)
    proc = Channel(source)
    h = object.__new__(server.Handler)
    h.request_version, h.command = 'HTTP/1.0', 'GET'
    h.requestline = 'GET /api/stream HTTP/1.0'
    h.log_message = lambda *args: None
    h.wfile = sink = Sink(pause, drop, delay)
    with patch.object(server, 'ensure_master', lambda: None), \
            patch.object(server.server_ssh, 'open_channel', lambda *a, **kw: proc):
        gc.collect()
        tracemalloc.start()
        cpu = time.process_time()
        start = time.perf_counter()
        h.stream_video('h=1080&fps=60' if fps == 60 else 'h=720&fps=30')
        source.worker.join(1)
        elapsed = time.perf_counter() - start
        cpu = time.process_time() - cpu
        peak = tracemalloc.get_traced_memory()[1]
        tracemalloc.stop()
    assert not source.worker.is_alive() and source.closed and proc not in server._live_tunnels
    assert sink.headers and sink.received == (0 if drop else count * size)
    assert drop or sink.crc == source.crc
    return dict(ms=round(elapsed * 1000, 3), cpu_ms=round(cpu * 1000, 3),
                peak_KiB=round(peak / 1024, 2), read=source.sent * size, delivered=sink.received)


if __name__ == '__main__':
    for name, args in [
        ('small', (4, 4096)),
        ('3M-30fps', (16, 12500, 30)),
        ('6M-60fps-slow-writer', (61, 12500, 60, 0, False, .012)),
        ('6M-60fps-resume', (61, 12500, 60, .35)),
        ('6M-60fps-drop', (180, 12500, 60, 3, True)),
        ('burst-1MiB-drop', (16, 65536, 0, .1, True)),
        ('burst-32MiB-drop', (512, 65536, 0, .1, True)),
        ('burst-32MiB-drain', (512, 65536)),
    ]:
        print(json.dumps(dict(case=name, samples=[run(*args) for _ in range(6)])), flush=True)
