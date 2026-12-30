"""python3 -B tests/bench_voice_wasm.py BASE_CHECKOUT CANDIDATE_CHECKOUT > samples.jsonl

Six alternating pairs of fresh loopback servers. OS cache is warm. A separate
client counts bytes, pauses for 100 ms or resets after 1 MiB. Only the traced
pass hashes bodies. Use untraced rows for CPU and wall times, traced rows for
peak Python allocations in the server. No model download or inference.
"""
import argparse
import gc
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import threading
import time
import tracemalloc

PREFIX = '/vendor/transformers/'
WASM = PREFIX + 'ort-wasm-simd-threaded.wasm'
CUT = 1 << 20
CONTROLS = {'worker': '/voice-worker.js', 'mjs': PREFIX + 'ort-wasm-simd-threaded.mjs',
            'js': PREFIX + 'transformers.min.js', 'unknown': PREFIX + 'missing.wasm'}
CASES = ('first', 'warm1', 'warm2', 'warm3', 'slow', 'drop', 'retry', *CONTROLS, 'restored')


def serve(root, trace):
    sys.path[:0] = [str(root / 'tests'), str(root / 'ui')]
    import sandbox  # noqa: F401
    import server
    assert Path(server.__file__).resolve() == root / 'ui/server.py'
    done = threading.Event()
    errors = []

    class Observed(server.LoopbackServer):
        def process_request_thread(self, *args):
            try:
                super().process_request_thread(*args)
            finally:
                self.wall = time.perf_counter_ns()
                self.cpu = time.process_time_ns()
                done.set()

        def handle_error(self, *args):
            errors.append(type(sys.exc_info()[1]).__name__)
            super().handle_error(*args)

    with Observed(('127.0.0.1', 0), server.Handler) as srv:
        srv.timeout = 10
        print(srv.server_port, flush=True)
        for case in CASES:
            done.clear()
            errors.clear()
            gc.collect()
            fds = len(os.listdir('/proc/self/fd')) if sys.platform == 'linux' else None
            print(case, flush=True)
            if input() != 'connected':
                raise RuntimeError('client not ready')
            if trace:
                tracemalloc.start()
            cpu, wall = time.process_time_ns(), time.perf_counter_ns()
            print('go', flush=True)
            srv.handle_request()
            if not done.wait(10):
                raise TimeoutError(case)
            peak = tracemalloc.get_traced_memory()[1] if trace else None
            tracemalloc.stop()
            assert errors == (['ClientGone'] if case == 'drop' else []), (case, errors)
            delta = len(os.listdir('/proc/self/fd')) - fds if fds is not None else None
            assert delta in (0, None), (case, delta)
            print(json.dumps(dict(peak_bytes=peak, wall_ms=(srv.wall - wall) / 1e6,
                                  cpu_ms=(srv.cpu - cpu) / 1e6, errors=errors, fd_delta=delta)), flush=True)


def receive(proc, port, case, trace):
    path = CONTROLS.get(case, WASM)
    digest = hashlib.sha256()
    count = 0
    paused = False
    if proc.stdout.readline().strip() != case:
        raise RuntimeError(f'server not ready for {case}')
    with socket.create_connection(('127.0.0.1', port), timeout=10) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        print('connected', file=proc.stdin, flush=True)
        if proc.stdout.readline().strip() != 'go':
            raise RuntimeError(f'server did not start {case}')
        start = time.perf_counter_ns()
        sock.sendall(f'GET {path} HTTP/1.0\r\nHost: 127.0.0.1:{port}\r\n\r\n'.encode())
        with sock.makefile('rb') as reply:
            status = int(reply.readline().split()[1])
            fields = http.client.parse_headers(reply)
            headers = sorted((k, v) for k, v in fields.items() if k.lower() != 'date')
            assert status == (404 if case == 'unknown' else 200)
            size = int(fields['Content-Length'])
            if path == WASM:
                assert size == 14264838 and fields['Content-Type'] == 'application/wasm'
            limit = CUT if case == 'drop' else size
            while count < limit:
                block = reply.read(min(65536, limit - count))
                if not block:
                    raise EOFError(case)
                count += len(block)
                if trace:
                    digest.update(block)
                if case == 'slow' and count >= CUT and not paused:
                    time.sleep(.1)
                    paused = True
            if case == 'drop':
                fmt = 'HH' if os.name == 'nt' else 'ii'
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack(fmt, 1, 0))
            elif reply.read(1):
                raise ValueError(f'extra bytes after {case}')
    client_ms = (time.perf_counter_ns() - start) / 1e6
    return dict(case=case, status=status, headers=headers, bytes=count, client_ms=client_ms,
                sha256=digest.hexdigest() if trace else None, **json.loads(proc.stdout.readline()))


def compare(roots, pairs):
    signatures = {}
    variants = list(zip(('main', 'candidate'), roots))
    with (roots[0] / 'ui/vendor/transformers-4.3.2' / Path(WASM).name).open('rb') as source:
        prefix = hashlib.sha256(source.read(CUT))
        full = prefix.copy()
        while block := source.read(65536):
            full.update(block)
    for pair in range(1, pairs + 1):
        for trace in (False, True):
            for variant, root in variants:
                cmd = [sys.executable, '-B', __file__, '--serve', str(root)]
                if trace:
                    cmd.append('--trace')
                with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as proc:
                    port = int(proc.stdout.readline())
                    for case in CASES:
                        row = receive(proc, port, case, trace)
                        if trace and case not in CONTROLS:
                            assert row['sha256'] == (prefix if case == 'drop' else full).hexdigest()
                        sig = (row['status'], row['headers'], row['bytes'], row['sha256'])
                        assert signatures.setdefault((case, trace), sig) == sig, (case, sig)
                        print(json.dumps(dict(pair=pair, variant=variant, trace=trace, **row)), flush=True)
                    if proc.wait(timeout=10):
                        raise RuntimeError(f'{variant} server failed')
        variants.reverse()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('roots', nargs='*', type=Path)
    parser.add_argument('--pairs', type=int, default=6)
    parser.add_argument('--serve', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--trace', action='store_true', help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.serve:
        serve(args.serve.resolve(), args.trace)
    elif len(args.roots) == 2 and args.pairs > 0:
        compare(args.roots, args.pairs)
    else:
        parser.error('provide base and candidate checkouts and a positive pair count')
