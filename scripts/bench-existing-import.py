"""Time local shortcut classification: python3 -B scripts/bench-existing-import.py CHECKOUT."""
import gc
import hashlib
import json
import statistics
import sys
import time
from pathlib import Path


def fixture(importer, count, managed):
    shortcuts = []
    checks = {}
    apps = []
    for index in range(count):
        folder = (f"/home/demo/Applications/Android/Example{index}" if index < managed
                  else f"/home/demo/Games/Game{index}")
        exe = folder + "/launch.sh"
        appid = 2**31 + index
        name = f"Example {index}"
        shortcuts.append(dict(name=name, appid=appid, exe=exe, start_dir=folder))
        checks[importer._shortcut_check_key(exe, folder)] = dict(
            exists=True, resolved=exe, display_resolved=exe, token=exe)
        if index < managed:
            apps.append(dict(package=f"org.example.game{index}", path=folder, shortcut=appid, label=name))
    return dict(home="/home/demo", home_aliases=["/var/home/demo"], steam_accounts=["12345"],
                cef=dict(active_account="12345", running=True, shortcuts=shortcuts),
                managed_android=apps, shortcut_checks=checks)


def main(checkout):
    sys.path.insert(0, str(Path(checkout).resolve() / "ui"))
    import frame_existing

    for count, managed in [(20, 5), (100, 0), (100, 25), (250, 50), (500, 100), (1000, 200)]:
        probe = fixture(frame_existing, count, managed)
        samples = []
        for _ in range(5):
            gc.collect()
            wall = time.perf_counter()
            cpu = time.process_time()
            result = frame_existing.analyze_probe(probe)
            samples.append((round((time.perf_counter() - wall) * 1000, 3),
                            round((time.process_time() - cpu) * 1000, 3)))
        digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()
        print(json.dumps(dict(n=count, managed=managed, ms=samples,
                              median=statistics.median(pair[0] for pair in samples),
                              counts=result["counts"], digest=digest)), flush=True)


if __name__ == "__main__":
    main(sys.argv[1])
