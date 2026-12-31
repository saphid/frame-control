"""Measure unchanged clip auto-sync ticks using a synthetic Frame on disk.

Run python3 -B bench/clip_autosync.py CHECKOUT. Each pair uses fresh sync
state, then repeats on that worker. No cache flush, SSH or interpreter startup.
"""
import argparse
import contextlib
import io
import json
import shlex
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


def session(folder, chunks):
    folder.mkdir(parents=True)
    for stream in range(2):
        (folder / f"init-stream{stream}.m4s").touch()
        for i in range(chunks // 2):
            (folder / f"chunk-stream{stream}-{i:07d}.m4s").touch()


def measure(fn):
    wall, cpu = time.perf_counter_ns(), time.process_time_ns()
    result = fn()
    return result, [(time.perf_counter_ns() - wall) / 1e6, (time.process_time_ns() - cpu) / 1e6]


def bench(root, count, rolling, history=0, mode="tick"):
    start = time.perf_counter()
    recordings = root / "10001" / "gamerecordings"
    # The clips predate the switch. No capture should trigger an export.
    ids = [f"10001/clips/clip_{i:05d}_20260101_120000/video/session" for i in range(count)]
    for clip_id in ids:
        session(recordings / clip_id.split("/", 1)[1], 40)
    if rolling:
        session(recordings / "video" / "buffer", rolling)
    setup_ms = (time.perf_counter() - start) * 1000
    calls, listings = [], []

    def transport(command, *, stdin, timeout):
        assert timeout == 60 and command.startswith("python3 - list") and stdin == source
        calls.append(command)
        if mode == "drop":
            raise server.Failure("port 22: Connection timed out")
        if mode == "slow":
            time.sleep(0.05)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            status = clips.main(shlex.split(command)[2:])
            assert status == 0
        return out.getvalue()

    def listing(device):
        result = server.autosync.list_clips(device)
        listings.append(result["clips"])
        return result

    def reject(*_):
        raise AssertionError("unexpected transfer")

    samples = {"first": [], "warm": []}
    source = Path(clips.__file__).read_text(encoding="utf-8")
    link = SimpleNamespace(active_device=lambda: {"id": "sample-a", "name": "Sample"})
    with patch.multiple(server, LINK=link, LOCAL=False, ssh=transport), patch.object(clips, "STEAM_USERDATA", root):
        for i in range(args.samples):
            worker = sync.AutoSync(reject, reject, listing, reject, lambda: "sample-a", lambda: False,
                                   offline=server.autosync.offline, path=root / f"sync-{i}.json",
                                   clock=lambda: 2_000_000_000, space=lambda _: 2**40)
            worker.update({"clips": True})
            if history:
                worker._mark("sample-a", "clips", [f"10001/clips/old_{j}" for j in range(history)])
            for phase in samples:
                calls.clear()
                listings.clear()
                result, elapsed = measure(server.list_clips if mode == "full" else worker.tick)
                samples[phase].append(elapsed)
                assert len(calls) == 1
                state = worker.state()
                assert not state["problem"] and not state["copied"] and not state["waiting"]
                if mode == "drop":
                    assert state["error"] == server.unreachable("port 22: Connection timed out")
                    assert result == (120 if phase == "first" else 240)
                    continue
                assert not state["error"]
                if mode == "full":
                    rows = result["clips"]
                    assert len(rows) == count + bool(rolling)
                else:
                    assert result == 60
                    rows, = listings
                assert [c["id"] for c in rows if c["kind"] == "clip"] == ids
    medians = {k: list(map(statistics.median, zip(*v))) for k, v in samples.items()}
    print(json.dumps(dict(mode=mode, clips=count, chunks=rolling, history=history, command=calls[0],
                          setup_ms=setup_ms, median_wall_cpu_ms=medians, samples_wall_cpu_ms=samples)), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("checkout", type=Path)
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--stress-only", action="store_true")
    args = parser.parse_args()
    sys.path[:0] = [str(args.checkout.resolve() / d) for d in ("tests", "ui")]
    import sandbox  # isolate the home and application data before importing server
    import frame_autosync as sync
    import frame_clips as clips
    import server

    cases = [(5, 14400)] if args.stress_only else [
        (5, 0), (5, 480), (5, 3600), (5, 14400), (100, 14400), (5, 14400, 5000),
        (5, 14400, 0, "slow"), (5, 14400, 0, "drop"), (5, 14400, 0, "full")]
    for case in cases:
        with tempfile.TemporaryDirectory() as folder:
            bench(Path(folder), *case)
