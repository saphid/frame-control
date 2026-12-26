#!/usr/bin/env python3
"""Run every test in tests/ in several processes at once, for CI.

The same tests as `python3 -m unittest discover -s tests`, which still works and is
the simpler choice for one module. Each batch gets a fresh process, so its own
tests/sandbox.py folders. The run fails unless every discovered test ran exactly once.
"""
import argparse
import collections
from concurrent.futures import ThreadPoolExecutor, as_completed
import faulthandler
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
BATCH = 60       # tests in one process, unless one module has more
# Modules that take minutes: a few tests to a process, started first.
SLOW = {"test_publish_release": 4, "test_release_qualifier": 6, "test_frame_pipeline": 12}
HANG = 1200      # seconds before a batch prints its stacks and dies


def flatten(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from flatten(item)
        else:
            yield item


def load(start):
    """Every test under start, by id, as unittest discovery finds them."""
    loader = unittest.TestLoader()
    tests = list(flatten(loader.discover(str(start))))
    return tests, loader.errors


def module_of(name):
    # A module that skips itself on import becomes unittest.loader.ModuleSkipped.<module>.
    return name.rsplit(".", 1)[1] if name.startswith("unittest.loader.") else name.split(".")[0]


def batches(ids):
    """Whole modules grouped up to BATCH tests; the slow ones cut up and put first."""
    modules = collections.OrderedDict()
    for name in ids:
        modules.setdefault(module_of(name), []).append(name)
    slow, rest, group = [], [], []
    for module, names in modules.items():
        if module in SLOW:
            size = SLOW[module]
            slow += [names[i:i + size] for i in range(0, len(names), size)]
        else:
            if group and len(group) + len(names) > BATCH:
                rest.append(group)
                group = []
            group = group + names
    if group:
        rest.append(group)
    return slow + sorted(rest, key=len, reverse=True)


class Result(unittest.TextTestResult):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.ran = []

    def startTest(self, test):
        super().startTest(test)
        self.ran.append(test.id())

    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        # setUpClass or setUpModule skipped: unittest never starts the tests it covers.
        covered = re.fullmatch(r"setUp(?:Class|Module) \((.+)\)", test.id())
        if covered:
            self.ran += [name for name in self.wanted if name.startswith(covered[1] + ".")]


def worker(start, request, response):
    """Runs one batch. Loads only the modules it needs."""
    faulthandler.dump_traceback_later(HANG, exit=True)
    wanted = json.loads(Path(request).read_text(encoding="utf-8"))
    sys.path.insert(0, str(start))
    loader = unittest.TestLoader()
    found = {}
    for module in dict.fromkeys(map(module_of, wanted)):
        found.update((test.id(), test) for test in flatten(loader.discover(str(start), pattern=module + ".py")))
    # A name that no longer loads is a KeyError here, never a silent skip.
    suite = unittest.TestSuite(found[name] for name in wanted)
    Result.wanted = wanted
    result = unittest.TextTestRunner(verbosity=2, resultclass=Result).run(suite)
    Path(response).write_text(json.dumps({"ran": result.ran, "skipped": len(result.skipped)}), encoding="utf-8")
    return 0 if result.wasSuccessful() else 1


def run_batch(start, folder, number, names, env):
    request, response, log = (folder / f"{number}.{kind}" for kind in ("in", "out", "log"))
    request.write_text(json.dumps(names), encoding="utf-8")
    began = time.monotonic()
    with log.open("wb") as output:
        code = subprocess.run([sys.executable, "-X", "faulthandler", str(Path(__file__).resolve()),
                               "--start", str(start), "--worker", str(request), str(response)],
                              cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT).returncode
    done = json.loads(response.read_text(encoding="utf-8")) if response.exists() else {"ran": [], "skipped": 0}
    return code, done, log.read_text(encoding="utf-8", errors="replace"), time.monotonic() - began


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 1),
                        help="processes at once (default: one per CPU, up to 8: our CI Mac does other work too)")
    parser.add_argument("--start", type=Path, default=ROOT / "tests", help=argparse.SUPPRESS)
    parser.add_argument("--worker", nargs=2, help=argparse.SUPPRESS)
    args = parser.parse_args()
    sys.path[0] = os.getcwd()  # as `python -m unittest` has it, not scripts/
    if args.worker:
        return worker(args.start, *args.worker)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="backslashreplace")  # Windows consoles
    # Importing the tests points HOME and more at a throwaway folder (tests/sandbox.py).
    # Each batch must start from the real environment and make its own.
    env, began = dict(os.environ), time.monotonic()
    tests, errors = load(args.start)
    if errors or not tests:
        print("\n".join(errors) or "No tests found", file=sys.stderr)
        return 1
    ids = [test.id() for test in tests]
    twice = [name for name, count in collections.Counter(ids).items() if count > 1]
    if twice:  # one would hide the other
        print(f"Tests share an id: {twice}", file=sys.stderr)
        return 1
    work = batches(ids)
    print(f"{len(ids)} tests in {len(work)} batches, {args.jobs} at a time", flush=True)
    ran, skipped, failed = collections.Counter(), 0, []
    with tempfile.TemporaryDirectory(prefix="ci-server-tests-") as folder, ThreadPoolExecutor(args.jobs) as pool:
        futures = {pool.submit(run_batch, args.start, Path(folder), n, names, env): (n, names)
                   for n, names in enumerate(work)}
        for future in as_completed(futures):
            number, names = futures[future]
            code, done, log, seconds = future.result()
            ran.update(done["ran"])
            skipped += done["skipped"]
            print(f"\n=== batch {number}: {len(names)} tests, {seconds:.0f}s, exit {code}\n{log}", flush=True)
            if code:
                failed.append((number, log))
    for number, log in failed:  # again at the end, where people look first
        print(f"\n=== FAILED batch {number}\n{log[-6000:]}", flush=True)
    wrong = sorted((collections.Counter(ids) - ran) + (ran - collections.Counter(ids)))
    if wrong:
        print(f"\n{len(wrong)} tests did not run exactly once: {wrong[:20]}", flush=True)
    print(f"\nRan {sum(ran.values())} tests in {time.monotonic() - began:.3f}s\n\n"
          f"{'FAILED' if failed or wrong else 'OK'} (skipped={skipped})", flush=True)
    return 1 if failed or wrong else 0


if __name__ == "__main__":
    sys.exit(main())
