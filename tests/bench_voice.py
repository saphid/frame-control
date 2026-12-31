"""Run python3 -B tests/bench_voice.py [checkout] in a fresh process for each sample group.

Measure Handler.do_GET against a synchronous counting writer. The first request
per case and five warm repeats exclude setup, tracing and digest verification.
Times are [wall, CPU] in ms. Synthetic files are already in the OS cache.
No listener, download or inference.
"""
import sandbox  # noqa: F401
import hashlib
import json
import sys
import time
import tracemalloc
from pathlib import Path
from unittest.mock import patch

root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root.resolve() / 'ui'))
import server  # noqa: E402

voice = server.frame_voice
decoder = 'onnx/decoder_model_merged_quantized.onnx'


class Sink:
    def __init__(self, mode, digest=False):
        self.mode = mode
        self.header = None
        self.digest = hashlib.sha256() if digest else None
        self.sent = self.largest = 0

    def write(self, data):
        if self.header is None:
            self.header = bytes(data)
            return len(data)
        if self.mode == 'slow' and not self.sent:
            time.sleep(.020)
        self.largest = max(self.largest, len(data))
        if self.mode == 'broken' and self.sent + len(data) > 1 << 20:
            if self.digest:
                self.digest.update(memoryview(data)[:(1 << 20) - self.sent])
            self.sent = 1 << 20  # socket accepted a prefix before disconnect
            raise BrokenPipeError
        if self.digest:
            self.digest.update(data)
        self.sent += len(data)
        return len(data)

    def flush(self):
        pass


def request(name, mode, digest=False):
    h = object.__new__(server.Handler)
    h.path = server.VOICE_MODEL_PREFIX + name
    h.requestline = 'GET ' + h.path + ' HTTP/1.0'
    h.command, h.request_version = 'GET', 'HTTP/1.0'
    h.headers = {'Host': '127.0.0.1'}
    h.log_message = lambda *args: None
    h.wfile = sink = Sink(mode, digest)
    try:
        h.do_GET()
    except server.ClientGone:
        assert mode == 'broken' and sink.sent == 1 << 20
    else:
        assert mode != 'broken' and sink.sent == voice.FILES[name][0]
    assert sink.header.startswith(b'HTTP/1.0 200 ')
    return sink


def measure(name, mode, expected):
    samples = []
    for _ in range(6):
        cpu, start = time.process_time_ns(), time.perf_counter_ns()
        request(name, mode)
        samples.append([(time.perf_counter_ns() - start) / 1e6, (time.process_time_ns() - cpu) / 1e6])
    tracemalloc.start()
    sink = request(name, mode)
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    digest = request(name, mode, True).digest.hexdigest()
    assert digest == expected
    print(json.dumps(dict(name=name, mode=mode, sent=sink.sent, largest=sink.largest,
                          sha256=digest, peak_bytes=peak, first_ms=samples[0], warm_ms=samples[1:])))


def main():
    folder = voice.model_dir()
    (folder / 'onnx').mkdir(parents=True)
    hashes = {}
    block = bytes(range(251)) * 1024
    for name, (size, _) in voice.FILES.items():
        digest = hashlib.sha256()
        with (folder / name).open('wb') as out:
            while size:
                digest.update(block[:size])
                size -= out.write(block[:size])
        hashes[name] = digest.hexdigest()
    (folder / voice.MARKER).write_text(json.dumps({k: v[1] for k, v in voice.FILES.items()}))
    with patch.object(server, 'ensure_master', side_effect=AssertionError):
        for name in ('config.json', 'tokenizer.json', 'onnx/encoder_model_quantized.onnx', decoder):
            measure(name, 'normal', hashes[name])
        measure(decoder, 'slow', hashes[decoder])
        with (folder / decoder).open('rb') as source:
            measure(decoder, 'broken', hashlib.sha256(source.read(1 << 20)).hexdigest())


if __name__ == '__main__':
    main()
