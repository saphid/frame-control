"""Compare local F-Droid reads. Run python3 -B bench/fdroid.py BASE_TREE NEW_TREE.

Each sample uses fresh processes, one synthetic built-in, a warm filesystem
cache and no network. Times exclude setup, imports and result validation.
"""
import argparse
import gc
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time


def package(i):
    return f'example.fake.item{i:05d}'


def row(source, i):
    pkg = package(i)
    icon = source['url'] + pkg + '/icon.png'
    versions = [dict(version=str(v), version_code=v, abis=['arm64-v8a'], min_sdk=23, size=4194304,
                     name=f'{pkg}-{v}.apk', sha256='a' * 64, updated='2026-06-12') for v in (3, 2, 1)]
    return dict(source=source['id'], id=pkg, package=pkg, name=f'Example {i:05d}',
                summary='Small offline viewer for documents, notes and photos', free=True, vr=None,
                icon=icon, images=dict(icon=icon, banner=None, screenshots=[]), developer='Example',
                page=source['url'], categories=[['Reading', 'Games', 'Office', 'System', 'Internet'][i % 5]],
                license='MIT', downloadable=True, versions=versions,
                **{k: v for k, v in versions[0].items() if k not in ('name', 'sha256')})


def rss():
    """Current resident KiB on Linux, after collecting unreachable objects."""
    gc.collect()
    status = Path('/proc/self/status')
    if status.exists():
        return int(next(line.split()[1] for line in status.read_text().splitlines() if line.startswith('VmRSS:')))


def measure(root, n, i, audit, browse_first):
    sys.path.insert(0, str(root.resolve() / 'ui'))
    from apk_sources import fdroid, search, _images
    import frame_host

    sid = f'invented-{n}'
    source = dict(id=sid, name='Example', kind='fdroid', url='https://fixture.invalid/repo/',
                  fingerprint='a' * 64, enabled=True, trust='community', builtin=True)
    search.modules = lambda: ([fdroid], [])
    fdroid.sources = lambda: [source]

    def forbidden(*args, **kwargs):
        raise AssertionError('unexpected download')

    fdroid._fetch = forbidden
    cache = frame_host.cache_dir('apk-sources', sid + '.json')
    if i == -1:
        setup = time.perf_counter()
        fdroid._write(cache, dict(version=fdroid.CACHE_VERSION, url=source['url'], fingerprint=source['fingerprint'],
                                  apps={package(j): row(source, j) for j in range(n)}))
        print(json.dumps(dict(bytes=cache.stat().st_size, setup_ms=(time.perf_counter() - setup) * 1000)))
        return
    result = {}
    installed = [dict(package=package(j), label='Example') for j in range(20)]
    first, other = package(n - i - 1), package(n - i - 20)
    actions = [
        ('cold', lambda: search.details(sid, first)),
        ('browse', lambda: search.search(source=sid)),
        ('detail', lambda: search.details(sid, other)),
        ('art20', lambda: search.artwork_for(installed)),
        ('exact', lambda: search.search(query=other, source=sid)),
        ('games', lambda: search.search(category='games', source=sid)),
    ]
    if browse_first:
        actions = actions[1:4]

    def normalize(value):
        if isinstance(value, dict):
            return {key: normalize(v) for key, v in value.items()}
        if isinstance(value, list):
            return [normalize(v) for v in value]
        if isinstance(value, str) and value.startswith('/source-image/'):
            return _images._urls[value.split('/')[-1]]
        return value

    result['start_kib'] = rss()
    for key, action in actions:
        start = time.perf_counter_ns()
        cpu = time.process_time_ns()
        out = action()
        cpu = time.process_time_ns() - cpu
        wall = time.perf_counter_ns() - start
        if key in ('cold', 'detail'):
            assert out['package'] == (first if key == 'cold' else other) and len(out['versions']) == 3
        elif key == 'art20':
            assert len(out) == 20 and all(out[package(j)]['icon'] for j in range(20))
        else:
            assert out['sources'][0]['status'] == 'ok' and not out['sources'][0]['stale']
            assert len(out['apps']) == dict(exact=1, games=min(n // 5, 300), browse=min(4 * n // 5, 300))[key]
        result[key] = dict(wall_ms=wall / 1e6, cpu_ms=cpu / 1e6)
        if audit:
            data = json.dumps(normalize(out), sort_keys=True).encode()
            result[key]['digest'] = hashlib.sha256(data).hexdigest()
        del out
    result['end_kib'] = rss()
    if sys.platform == 'linux':
        import resource
        result['peak_kib'] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(json.dumps(result))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('roots', nargs='+', type=Path)
    parser.add_argument('--sizes', nargs='+', type=int, default=[100, 1000, 6000, 12000])
    parser.add_argument('--samples', type=int, default=5)
    parser.add_argument('--audit', action='store_true', help='also compare output, separate from timings')
    parser.add_argument('--browse-first', action='store_true', help='start cold with browse, then detail and artwork')
    parser.add_argument('--worker', type=int, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker is not None:
        return measure(args.roots[0], args.sizes[0], args.worker, args.audit, args.browse_first)
    for n in args.sizes:
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, HOME=tmp, USERPROFILE=tmp, LOCALAPPDATA=tmp, APPDATA=tmp,
                       XDG_CONFIG_HOME=tmp, XDG_CACHE_HOME=tmp, XDG_DATA_HOME=tmp, XDG_STATE_HOME=tmp,
                       FRAME_CONTROL_DATA_DIR=tmp, FRAME_CONTROL_TELEMETRY='0', FRAME_COMPAT_SEARCH_REPORTS='0')

            def worker(index, i):
                cmd = [sys.executable, '-B', __file__, str(args.roots[index]), '--sizes', str(n), '--worker', str(i)]
                if args.browse_first:
                    cmd.append('--browse-first')
                return json.loads(subprocess.check_output(cmd + (['--audit'] if args.audit else []), env=env))

            fixture = worker(0, -1)
            order = list(range(len(args.roots)))
            for i in range(args.samples):
                digests = []
                for index in order:
                    result = worker(index, i)
                    print(json.dumps(dict(n=n, sample=i, tree=index, **fixture, **result)), flush=True)
                    if args.audit:
                        digests.append({k: v['digest'] for k, v in result.items() if isinstance(v, dict)})
                if args.audit:
                    assert all(d == digests[0] for d in digests)
                order.reverse()


if __name__ == '__main__':
    main()
