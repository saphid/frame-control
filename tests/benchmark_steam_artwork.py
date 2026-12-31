"""Time shortcut artwork with synthetic files and an in-memory Steam endpoint.

Run python3 -B tests/benchmark_steam_artwork.py ROOT configure 2097152
or replace configure with send for just WebSocket framing and sendall.
Size is the encoded image payload in bytes, excluding CDP and frame headers.
"""
import argparse
import base64
import json
from pathlib import Path
import statistics
import sys
import tempfile
import time
from unittest.mock import patch


class Endpoint:
    def __init__(self, delay):
        self.delay = delay
        self.sent = 0

    def sendall(self, data):
        if data.startswith(b'GET '):
            self.reply = b'HTTP/1.1 101 Switching Protocols\r\n\r\n'
            return
        if self.delay:
            time.sleep(self.delay)
        self.sent = len(data)
        body = b'{"id":1,"result":{"result":{"value":{"warnings":[]}}}}'
        self.reply = bytes([0x81, len(body)]) + body

    def recv(self, size):
        data, self.reply = self.reply[:size], self.reply[size:]
        return data

    def close(self):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('case', choices=['send', 'configure'])
    parser.add_argument('size', type=int)
    parser.add_argument('--delay-ms', type=float, default=0)
    args = parser.parse_args()
    sys.path.insert(0, str(args.root.resolve() / 'frame/android'))
    import steam_shortcuts as art

    if args.size % 16 or not 0 < args.size <= art.MAX_ART * 16 // 3:
        parser.error('size must be a positive multiple of 16 within the four-slot limit')
    endpoint = Endpoint(args.delay_ms / 1000)
    with tempfile.TemporaryDirectory() as tmp, \
            patch.object(art, 'target_ws', lambda: 'ws://synthetic:80/test'), \
            patch.object(art.socket, 'create_connection', lambda *a, **kw: endpoint):
        if args.case == 'send':
            data = base64.b64encode(bytes(args.size * 3 // 4))
            ws = object.__new__(art.WS)
            ws.s = endpoint

            def run():
                ws._send_frame(1, data)
        else:
            slots = {}
            for name in art.ASSETS:
                path = Path(tmp) / (name + '.png')
                path.write_bytes(bytes(1024 if name == 'icon' else args.size * 3 // 16))
                slots[name] = str(path)

            def run():
                return art.configure(42, 'Puzzle', '/game', '/', '/icon.png', False, slots)

        # First invocation separately, then five warm calls. Exclude setup and validation.
        wall, cpu = [], []
        for _ in range(6):
            endpoint.sent = 0
            start, process = time.perf_counter_ns(), time.process_time_ns()
            result = run()
            cpu.append((time.process_time_ns() - process) / 1e6)
            wall.append((time.perf_counter_ns() - start) / 1e6)
            assert endpoint.sent > args.size
            if args.case == 'configure':
                assert result == {'warnings': []}
        print(json.dumps(dict(case=args.case, size=args.size, sent=endpoint.sent,
                              delay_ms=args.delay_ms, first_ms=[wall[0], cpu[0]],
                              wall_ms=wall[1:], cpu_ms=cpu[1:],
                              med_wall=statistics.median(wall[1:]), med_cpu=statistics.median(cpu[1:]))))


if __name__ == '__main__':
    main()
