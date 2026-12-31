"""Linux, loopback-only namespace, CPython 3.12. Run with -B from the checkout.

Alternate source-only and cached desktop server starts. Fresh application homes
and one reopen, warm filesystem caches. No Electron or installer is involved.
"""
import http.client
import json
import os
from pathlib import Path
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
PYTHON = [sys.executable, '-I', '-u', '-B', '-X', 'utf8']


def stage(resources, cache=None):
    config = json.loads((ROOT / 'app/package.json').read_text())
    for item in config['build']['extraResources']:
        if item['to'] not in ('ui', 'ui/apk_sources', 'apk-catalog', 'frame/android', 'scripts'):
            continue
        source = ROOT / 'app' / item['from']
        if item['from'] == 'build/deps/ui-bytecode':
            if cache is None:
                continue
            source = cache
        for mask in item['filter']:
            for file in source.glob(mask):
                if file.is_file():
                    dest = resources / item['to'] / file.relative_to(source)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, dest)
    for path in resources.rglob('*'):
        path.chmod(0o555 if path.is_dir() else 0o444)
    resources.chmod(0o555)


def sample(resources, home, tools):
    env = dict(HOME=str(home), PATH=str(tools), TMPDIR=str(home), FRAME_CONTROL_APP='1',
               FRAME_CONTROL_PACKAGED='1', FRAME_CONTROL_TELEMETRY='0', FRAME_CONTROL_NO_UPDATE_CHECK='1',
               FRAME_CONTROL_DATA_DIR=str(home / 'data'), FRAME_CONTROL_SSH_DIR=str(home / '.ssh'),
               FRAME_ALIAS='synthetic-no-device')
    for key in ('CONFIG', 'DATA', 'CACHE', 'STATE'):
        env[f'XDG_{key}_HOME'] = str(home / key)
    cmd = PYTHON + [str(resources / 'ui/server.py'), '--port', '0', '--exit-on-eof']
    start = time.perf_counter()
    with subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env) as server:
        try:
            if not select.select([server.stdout], [], [], 30)[0]:
                raise TimeoutError('Server did not announce a port')
            port = int(re.search(rb'127.0.0.1:(\d+)', server.stdout.readline())[1])
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=10)
            conn.request('GET', '/')
            response = conn.getresponse()
            page = response.read()
            wall = time.perf_counter() - start
            stat = Path('/proc', str(server.pid), 'stat').read_text().split()
            cpu = (int(stat[13]) + int(stat[14])) / os.sysconf('SC_CLK_TCK')
            conn.close()
            assert response.status == 200 and page == (resources / 'ui/index.html').read_bytes()
            return dict(wall_ms=round(wall * 1000, 1), cpu_ms=round(cpu * 1000, 1), bytes=len(page))
        finally:
            server.stdin.close()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                raise
            assert server.returncode == 0


def run(tmp):
    tools = tmp / 'bin'
    tools.mkdir()
    (tools / 'ssh').write_text('#!/bin/sh\nif [ "$1" = -V ]; then echo OpenSSH_9.9 >&2; exit 0; fi\nexit 255\n')
    (tools / 'ssh').chmod(0o755)
    cache = tmp / 'bytecode'
    subprocess.run(PYTHON + ['-S', str(ROOT / 'app/build/precompile-ui.py'), str(ROOT / 'ui'), str(cache), '3.12'],
                   check=True)
    stage(tmp / 'source')
    stage(tmp / 'cached', cache)
    assert list((tmp / 'cached/ui').rglob('*.pyc'))
    for i in range(6):
        for count in (0, 1, 100):
            for mode in (('cached', 'source') if i % 2 else ('source', 'cached')):
                with tempfile.TemporaryDirectory(dir=tmp) as folder:
                    home = Path(folder)
                    if count:
                        devices = [dict(alias=f'synthetic-{j}', id=f'stub{j}', name=f'Fixture {j}', user='deck',
                                        port=22, addresses=[dict(host='192.0.2.10', kind='lan', networks=[])])
                                   for j in range(count)]
                        (home / 'data').mkdir()
                        (home / 'data/devices.json').write_text(json.dumps(dict(active='stub0', devices=devices, networks={})))
                    for kind in (('new', 'reopen') if count == 1 else ('new',)):
                        result = sample(tmp / mode, home, tools)
                        print(json.dumps(dict(i=i, mode=mode, n=count, kind=kind, **result)), flush=True)


if __name__ == '__main__':
    if not sys.platform.startswith('linux'):
        raise SystemExit('This benchmark requires Linux.')
    links = json.loads(subprocess.check_output(['ip', '-j', 'link', 'show']))
    if [link['ifname'] for link in links if 'UP' in link['flags']] != ['lo']:
        raise SystemExit('Use a Linux network namespace with only loopback enabled.')
    with tempfile.TemporaryDirectory() as work:
        run(Path(work))
