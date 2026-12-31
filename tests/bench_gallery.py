"""Offline Linux gallery timings. Use python3 -B tests/bench_gallery.py SOURCE 5 with Node 22+.

The real handler runs the remote commands in a temporary home. Cold means
a new gallery, warm means the same gallery. Only transport delay is simulated.
"""
import os
import resource
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

root = Path(sys.argv[1]).resolve()
sys.path[:0] = [str(root / 'tests'), str(root / 'ui')]
import sandbox  # noqa: F401
os.environ.update(FRAME_ALIAS='gallery-fixture', FRAME_UI_KEY='1', FRAME_LOCAL='0')
import server

home = Path.home()
folder = home / server.SHOT_ROOT / '99/760/remote/42/screenshots'
thumbs = folder / 'thumbnails'
thumbs.mkdir(parents=True)
lock = threading.Lock()


def cpu():
    children = resource.getrusage(resource.RUSAGE_CHILDREN)
    return time.process_time() + children.ru_utime + children.ru_stime


def fake_ssh(argv, **kwargs):
    cmd = argv[-1]
    assert cmd == server.LIST_SHOTS or cmd.startswith(('if [ -s ', 'python3 -ISB - '))
    with lock:
        stats['ssh'] += 1
        stats['active'] += 1
        stats['peak'] = max(stats['peak'], stats['active'])
        drop = case == 'loss' and stats['ssh'] == 3
    try:
        if delay:
            time.sleep(delay / 1000)
        started_cpu = cpu()
        result = subprocess.run(['/bin/sh', '-c', cmd], cwd=home, **kwargs)
        stats['bytes'] += len(result.stdout)
        if case == 'cpu':  # double the observed command CPU cost in wall time
            time.sleep(cpu() - started_cpu)
        if case == 'slow':
            time.sleep(len(result.stdout) / (1024 * 1024))
        if drop:
            return subprocess.CompletedProcess(argv, 1, b'', b'lost reply')
        return result
    finally:
        with lock:
            stats['active'] -= 1


class Fixture(server.Handler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        global stats, delay, case, started
        url = urlsplit(self.path)
        if url.path in ("/api/start", "/api/warm", "/api/stats") and not self.local_request():
            return
        if url.path == "/api/start":
            q = parse_qs(url.query)
            delay, case = int(q['delay'][0]), q['kind'][0]
            count = int(q["n"][0])
            if not 1 <= count <= 500 or not 0 <= delay <= 50:
                return self.send_json({}, 400)
            for p in [*thumbs.glob('*.*'), *folder.glob('*.*')]:
                p.unlink()
            for i in range(count):
                name = f"20260101120000_{i}.{'jpg' if i % 2 == 0 else 'png'}"
                p = folder / name
                data = bytes([i % 256]) * (8192 + i % 17)
                p.write_bytes(data + b'full')
                os.utime(p, (1767268800-i,)*2)
                if case != 'fallback' or i != 2:
                    (thumbs / name).write_bytes(data)
        if url.path in ('/api/start', '/api/warm'):
            stats = dict(http=0, ssh=0, active=0, peak=0, bytes=0)
            case = case if url.path == '/api/start' else 'warm'
            started = cpu()
            return self.send_json({})
        if url.path == '/api/stats':
            return self.send_json(dict(stats, serverCpu=(cpu()-started)*1000))
        assert url.path in ('/api/shots', '/api/shots/image', '/api/shots/thumbs')
        stats['http'] += 1
        super().do_GET()


server.frame_host.run_ssh = fake_ssh
with server.LoopbackServer(('127.0.0.1', 0), Fixture) as http:
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    try:
        subprocess.run(['node', str(Path(__file__).with_suffix('.cjs')), str(root), str(http.server_port),
                        *sys.argv[2:]], check=True, timeout=500)
    finally:
        http.shutdown()
        thread.join()
