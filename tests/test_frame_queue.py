"""The trusted CI worker, with a disposable queue, device directory and transport."""
import sandbox  # noqa: F401
import contextlib
import io
import json
import os
import runpy
import shutil
import signal
import sqlite3
import time
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'automation'))
import frame_queue as queue
import frame_probe as probe
import frame_idle as idle

IDLE = """print('{"activity":3,"battery":[70],"proximity":[0],"idle":true}')"""


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux CI worker')
class Queue(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.check = self.root / 'sample.py'
        self.check.write_text('print("ok")')
        paths = patch.object(queue, 'CHECKS', self.root)
        paths.start()
        self.addCleanup(paths.stop)

    def cli(self, *args, code=0):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            self.assertEqual(queue.main(['--state-dir', str(self.root), *args]), code)
        return json.loads(stdout.getvalue())

    def add(self, ref='build-1'):
        return self.cli('enqueue', 'sample', '--issue', '31', '--ref', ref)['id']

    def test_reopen_deduplicate_and_retry_until_available(self):
        first = self.add()
        self.assertEqual(self.add(), first)
        second = self.add('build-2')
        with patch.object(queue, 'dispatch', side_effect=[
                ('queued', 'offline'), ('queued', 'busy'), ('passed', 'ok'), ('failed', 'bad')]) as run:
            for reason in ('offline', 'busy'):
                self.assertEqual(self.cli('tick')['detail'], reason)
                self.cli('result', str(first), code=2)
            self.assertEqual(self.cli('tick')['id'], first)
            self.assertEqual(self.add(), first)
            self.assertEqual(self.cli('result', str(first))['issue'], 31)
            self.assertEqual(self.cli('tick')['id'], second)
            self.cli('result', str(second), code=1)
            self.assertIsNone(self.cli('tick'))
            self.assertEqual(run.call_count, 4)

    def test_crash_recovery_and_no_overlapping_worker(self):
        job = self.add()
        def interrupted(*args):
            self.assertIsNone(self.cli('tick'))
            self.assertEqual(self.cli('result', str(job), code=2)['state'], 'running')
            raise InterruptedError
        with patch.object(queue, 'dispatch', interrupted), self.assertRaises(InterruptedError):
            self.cli('tick')
        with patch.object(queue, 'dispatch', return_value=('passed', 'ok')):
            self.assertEqual(self.cli('tick')['id'], job)
            self.assertEqual(self.cli('result', str(job))['attempts'], 2)

    def test_cancellation_and_changed_probe_do_not_run(self):
        job = self.add()
        self.cli('cancel', str(job))
        self.assertEqual(self.cli('result', str(job), code=1)['state'], 'cancelled')
        self.add('other')
        self.check.write_text('raise SystemExit(0)')
        with patch.object(queue, 'dispatch') as run:
            self.assertEqual(self.cli('tick')['state'], 'failed')
            run.assert_not_called()
        for name in ('../sample', 'foo;bar', '/bin/sh', 'missing'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                queue.source(name)

    def installer(self):
        checkout = self.root / 'repo'
        for file in ('automation/install-frame-queue.sh', 'automation/frame_probe.py', 'automation/frame_queue.py',
                     'automation/frame_idle.py', 'automation/systemd/frame-queue.timer',
                     'automation/systemd/frame-queue.service', 'tests/smoke/frame_smoke.py',
                     'ui/frame_status.py', 'ui/frame_steam.py'):
            (checkout / file).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / file, checkout / file)
        (checkout / 'automation/frame_checks').mkdir()
        systemctl = self.root / 'systemctl'
        systemctl.write_text('#!/bin/sh\necho "$@" >> "$HOME/calls"\n')
        systemctl.chmod(0o700)

        def install():
            subprocess.run(['sh', 'automation/install-frame-queue.sh'], cwd=checkout, check=True,
                           env={'HOME': str(self.root), 'PATH': f'{self.root}:/usr/bin:/bin'},
                           capture_output=True)

        return checkout / 'automation/frame_checks', self.root / '.local/share/frame-queue', install

    def test_upgrade_retires_managed_check_but_preserves_operator_and_pause(self):
        checks, dest, install = self.installer()
        retired = checks / 'retired.py'
        retired.write_text("print('retired')")
        install()
        directory = dest / 'automation/frame_checks'
        (directory / 'private.py').write_text('print("private")')
        with patch.object(queue, 'CHECKS', dest / 'worker/automation/frame_checks'), \
                patch.object(queue, 'OPERATORS', directory), patch.object(queue, 'dispatch') as run:
            self.cli('enqueue', 'retired', '--ref', 'first')
            retired.unlink()
            install()
            self.assertEqual(self.cli('tick')['state'], 'failed')
            with self.assertRaises(ValueError):
                self.cli('enqueue', 'retired', '--ref', 'next')
            self.assertEqual(queue.source('private'), 'print("private")')
            self.assertEqual((self.root / 'calls').read_text().count('enable'), 1)
            run.assert_not_called()

    def test_collision_and_interrupted_copy_never_publish_partial_upgrades(self):
        checks, dest, install = self.installer()
        (checks / 'current.py').write_text('original')
        install()
        installed = dest / 'worker/automation/frame_checks'
        private = dest / 'automation/frame_checks/zulu.py'
        private.write_text('operator')
        (checks / 'current.py').write_text('updated')
        (checks / 'alpha.py').write_text('new')
        (checks / 'zulu.py').write_text('collision')

        def unchanged():
            self.assertEqual(list(installed.iterdir()), [installed / 'current.py'])
            self.assertEqual((installed / 'current.py').read_text(), 'original')
            self.assertEqual(private.read_text(), 'operator')
            self.assertFalse((installed / 'alpha.py').exists())

        with self.assertRaises(subprocess.CalledProcessError) as error:
            install()
        self.assertIn(b'zulu.py', error.exception.stderr)
        unchanged()
        (checks / 'zulu.py').unlink()
        stub = self.root / 'install'
        for failure in ('exit 1', 'kill -TERM "$PPID"'):
            stub.write_text('#!/bin/sh\n/usr/bin/install "$@" || exit 1\n'
                            f'case "$*" in *alpha.py*) {failure} ;; esac\n')
            stub.chmod(0o700)
            with self.assertRaises(subprocess.CalledProcessError):
                install()
            unchanged()
        stub.unlink()
        install()
        self.assertEqual((installed / 'alpha.py').read_text(), 'new')
        self.assertEqual((installed / 'current.py').read_text(), 'updated')
        (checks / 'alpha.py').unlink()
        install()
        self.assertFalse((installed / 'alpha.py').exists())
        self.assertEqual(private.read_text(), 'operator')
        self.assertEqual((self.root / 'calls').read_text().count('enable'), 1)

    def test_operator_changes_during_staging_survive_without_stale_dispatch(self):
        checks, dest, install = self.installer()
        (checks / 'sample.py').write_text('managed')
        install()
        operators = dest / 'automation/frame_checks'
        managed = dest / 'worker/automation/frame_checks'
        for name in ('edit.py', 'gone.py'):
            (operators / name).write_text('old')
        stub = self.root / 'install'
        stub.write_text("""#!/bin/sh
set -eu
case "$*" in *frame_queue.py*)
  op="$HOME/.local/share/frame-queue/automation/frame_checks"
  printf new > "$op/edit.py"
  rm "$op/gone.py"
esac
exec /usr/bin/install "$@"
""")
        stub.chmod(0o700)
        with patch.object(queue, 'CHECKS', managed), patch.object(queue, 'OPERATORS', operators), \
                patch.object(queue, 'dispatch') as run:
            for name in ('edit', 'gone'):
                self.cli('enqueue', name, '--ref', 'first')
            install()
            self.assertEqual(queue.source('edit'), 'new')
            with self.assertRaises(ValueError):
                self.cli('enqueue', 'gone', '--ref', 'second')
            for _ in range(2):
                self.assertEqual(self.cli('tick')['state'], 'failed')
            run.assert_not_called()
            (operators / 'sample.py').write_text('ambiguous')
            with self.assertRaises(ValueError):
                queue.source('sample')

    def test_migration_keeps_operator_path_and_paused_timer(self):
        checks, dest, install = self.installer()
        (checks / 'status.py').write_text('new')
        directory = dest / 'automation/frame_checks'
        directory.mkdir(parents=True)
        (directory / 'status.py').write_text('old')
        (directory / 'retired.py').write_text('old')
        (directory / 'mine.py').write_text('private')
        (dest / 'managed-checks').write_text('status.py\nretired.py\n')
        (dest / 'automation/frame_queue.py').write_text('old')
        timer = self.root / '.config/systemd/user/frame-queue.timer'
        timer.parent.mkdir(parents=True)
        timer.touch()
        before = directory.stat().st_ino
        install()
        self.assertEqual(before, directory.stat().st_ino)
        # Neither the changed nor the withdrawn script is usable by an old tick.
        self.assertEqual(list(directory.iterdir()), [directory / 'mine.py'])
        self.assertNotIn('enable', (self.root / 'calls').read_text())
        cli = self.root / '.local/bin/frame-queue'
        def submit(name):
            return subprocess.run([sys.executable, '-I', str(cli), 'enqueue', name, '--ref', 'one'],
                                  env={'HOME': str(self.root)}, capture_output=True)
        self.assertEqual(submit('retired').returncode, 1)
        self.assertEqual(json.loads(submit('mine').stdout)['sha'], queue.digest('private'))
        (directory / 'mine.py').unlink()
        install()
        self.assertEqual(submit('mine').returncode, 1)
        self.assertEqual(submit('retired').returncode, 1)
        (directory / 'status.py').write_text('operator replacement')
        self.assertEqual(submit('status').returncode, 1)
        with self.assertRaises(subprocess.CalledProcessError):
            install()
        self.assertEqual((directory / 'status.py').read_text(), 'operator replacement')
        self.assertNotIn('enable', (self.root / 'calls').read_text())

    def timer(self, action, success=True):
        cmd = [sys.executable, '-I', self.root / '.local/bin/frame-queue', action]
        result = subprocess.run(cmd, capture_output=True,
                                env={'HOME': str(self.root), 'PATH': f'{self.root}:/usr/bin:/bin'})
        self.assertEqual(result.returncode == 0, success, result.stderr)

    def check_activation_retry(self, step):
        _, _, install = self.installer()
        (self.root / 'systemctl').write_text(f"""#!/bin/sh
echo "$@" >> "$HOME/calls"
if [ "$2" = "{step}" ] && [ ! -f "$HOME/failed" ]; then
  touch "$HOME/failed"
  exit 1
fi
""")
        with self.assertRaises(subprocess.CalledProcessError):
            install()
        state = self.root / '.local/state/frame-queue'
        self.assertTrue((state / 'activation-pending').exists())
        hold = state / 'review-hold'
        hold.touch()
        calls = self.root / 'calls'
        before = calls.read_text().count('enable')
        install()
        self.assertEqual(calls.read_text().count('enable'), before)
        self.timer('resume', success=False)
        hold.unlink()
        install()
        self.assertEqual(calls.read_text().count('enable'), before)
        self.timer('resume')
        self.assertFalse((state / 'activation-pending').exists())
        install()
        self.assertEqual(calls.read_text().count('enable'), before + 1)

    def test_reload_failure_retries_first_activation(self):
        self.check_activation_retry('daemon-reload')

    def test_enable_failure_retries_first_activation(self):
        self.check_activation_retry('enable')

    def installed(self, dest, *args):
        # Load through the service path to exercise the old and new layouts.
        module = runpy.run_path(str(dest / 'automation/frame_queue.py'))
        module['tick'].__globals__['dispatch'] = lambda code: ('passed', 'simulated')
        state = self.root / '.local/state/frame-queue'
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            self.assertEqual(module['main'](['--state-dir', str(state), *args]), 0)
        return json.loads(output.getvalue())

    def test_manual_pause_is_independent_of_first_tick(self):
        import fcntl
        for first in ('none', 'busy', 'empty', 'job'):
            with self.subTest(first=first), tempfile.TemporaryDirectory() as home, \
                    patch.object(self, 'root', Path(home)):
                checks, dest, install = self.installer()
                (checks / 'sample.py').write_text('pass')
                state = self.root / '.local/state/frame-queue'
                state.mkdir(parents=True)
                hold = state / 'review-hold'
                hold.touch()
                install()
                self.assertIsNone(self.installed(dest, 'tick'))
                hold.unlink()
                self.timer('resume')
                if first == 'busy':
                    with (state / 'worker.lock').open('a') as lock:
                        fcntl.flock(lock, fcntl.LOCK_EX)
                        self.assertIsNone(self.installed(dest, 'tick'))
                elif first == 'empty':
                    self.assertIsNone(self.installed(dest, 'tick'))
                elif first == 'job':
                    self.installed(dest, 'enqueue', 'sample', '--ref', 'first')
                    self.assertEqual(self.installed(dest, 'tick')['state'], 'passed')
                self.timer('pause')
                self.installed(dest, 'enqueue', 'sample', '--ref', 'second')
                install()
                self.assertIsNone(self.installed(dest, 'tick'))
                calls = (self.root / 'calls').read_text().splitlines()
                self.assertEqual(calls[-2:], ['--user disable --now frame-queue.timer', '--user daemon-reload'])
                self.timer('resume')
                self.assertEqual(self.installed(dest, 'tick')['ref'], 'second')

    def legacy(self, manifest):
        checks, dest, install = self.installer()
        original = dest / 'automation/frame_checks'
        original.mkdir(parents=True)
        (original / 'private.py').write_text('private')
        (checks / 'status.py').write_text('print("ok")')
        shutil.copyfile(checks / 'status.py', original / 'status.py')
        shutil.copyfile(ROOT / 'automation/frame_queue.py', dest / 'automation/frame_queue.py')
        (dest / 'ui').mkdir()
        shutil.copyfile(ROOT / 'ui/frame_status.py', dest / 'ui/frame_status.py')
        if manifest:
            (dest / 'managed-checks').write_text('status.py\n')
        return dest, original, install

    def test_migration_during_a_legacy_sqlite_wait(self):
        child = """
import runpy, sqlite3, sys
module = runpy.run_path(sys.argv[1])
module['main'].__globals__['dispatch'] = lambda code: ('passed', 'stub')
connect = sqlite3.connect
def opened(path):
    db = connect(path, timeout=30)
    print('opened', flush=True)
    return db
sqlite3.connect = opened
module['main'](['tick'])
"""
        for manifest, withdrawn in ((True, False), (False, False), (True, True)):
            with self.subTest(manifest=manifest, withdrawn=withdrawn), tempfile.TemporaryDirectory() as home, \
                    patch.object(self, 'root', Path(home)):
                dest, original, install = self.legacy(manifest)
                if withdrawn:
                    (self.root / 'repo/automation/frame_checks/status.py').unlink()
                request = ('enqueue', 'status', '--ref', 'first')
                first = self.installed(dest, *request)
                db = sqlite3.connect(self.root / '.local/state/frame-queue/jobs.sqlite')
                with contextlib.closing(db):
                    db.execute('BEGIN EXCLUSIVE')
                    cmd = [sys.executable, '-I', '-c', child, dest / 'automation/frame_queue.py']
                    with subprocess.Popen(cmd, env={'HOME': home}, stdout=subprocess.PIPE, text=True) as old:
                        try:
                            self.assertEqual(old.stdout.readline().strip(), 'opened')
                            install()
                            self.assertIsNone(old.poll())
                        finally:
                            db.rollback()
                        output, _ = old.communicate(timeout=10)
                        result = json.loads(output)
                if withdrawn:
                    self.assertEqual(result['state'], 'failed')
                    self.assertIn('missing', result['detail'])
                    continue
                self.assertEqual(result['state'], 'passed')
                current = self.installed(dest, *request)
                self.assertEqual((current['id'], current['sha']), (first['id'], first['sha']))
                self.assertEqual((current['state'], current['attempts']), ('passed', 1))
                self.assertIsNone(self.installed(dest, 'tick'))
                self.assertEqual((original / 'private.py').read_text(), 'private')

    def test_interrupted_migration_preserves_job_and_digest(self):
        for manifest in (True, False):
            for command, pattern in [('python3', '*'), ('ln', '*automation/frame_queue.py*'),
                                     ('ln', '*bin/frame-queue*')]:
                with self.subTest(manifest=manifest, command=command), tempfile.TemporaryDirectory() as home, \
                        patch.object(self, 'root', Path(home)):
                    dest, original, install = self.legacy(manifest)
                    request = ('enqueue', 'status', '--ref', 'unchanged')
                    first = self.installed(dest, *request)
                    stub = self.root / command
                    stub.write_text(f"""#!/bin/sh
case "$*" in {pattern}) kill -TERM "$PPID"; exit 1 ;; esac
exec /usr/bin/{command} "$@"
""")
                    stub.chmod(0o700)
                    with self.assertRaises(subprocess.CalledProcessError):
                        install()
                    stub.unlink()
                    result = self.installed(dest, 'tick')
                    self.assertEqual(result['state'], 'passed')
                    install()
                    current = self.installed(dest, *request)
                    self.assertEqual((current['id'], current['sha']), (first['id'], first['sha']))
                    self.assertEqual((current['state'], current['attempts']), ('passed', 1))
                    self.assertEqual((original / 'private.py').read_text(), 'private')

    def test_bad_diagnostics_never_stall_next_job(self):
        self.check.write_text('import sys; sys.stderr.buffer.write(bytes([255])); sys.exit(3)')
        self.add()
        (self.root / 'next.py').write_text('print("ok")')
        second = self.cli('enqueue', 'next', '--ref', '2')
        def synthetic(code):
            return probe.run(self.root / 'lock', IDLE, code)
        with patch.object(queue, 'dispatch', synthetic), patch.object(probe, 'game_running', return_value=False):
            self.assertEqual(self.cli('tick')['state'], 'failed')
            self.assertEqual(self.cli('tick')['id'], second['id'])
            self.assertEqual(self.cli('result', str(second['id']))['state'], 'passed')


class Device(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.lock = Path(tmp.name) / 'frame-test.lock'

    def test_foreign_lock_never_read_or_released(self):
        self.lock.mkdir()
        (self.lock / 'owner').write_text('other')
        with patch.object(probe, 'ready') as preflight:
            self.assertEqual(probe.run(self.lock, '', '')[0], 'queued')
            preflight.assert_not_called()
        self.assertEqual((self.lock / 'owner').read_text(), 'other')

    def test_release_on_failure_and_never_certify_lost_lock(self):
        with patch.object(probe, 'ready', return_value=True):
            self.assertEqual(probe.run(self.lock, '', 'raise SystemExit(1)')[0], 'failed')
            self.assertFalse(self.lock.exists())
            code = f'open({str(self.lock / "owner")!r}, "w").write("other"); print("ok")'
            self.assertEqual(probe.run(self.lock, '', code)[0], 'failed')
        self.assertEqual((self.lock / 'owner').read_text(), 'other')

    def test_in_use_unknown_and_low_battery_defer(self):
        for changes in ({'activity': 1}, {'activity': None}, {'battery': []}, {'battery': [19]},
                        {'proximity': []}, {'proximity': [0, 11]}, {'proximity': [True]}):
            data = dict(activity=3, battery=[75], proximity=[2.5], idle=True)
            data.update(changes)
            with self.subTest(changes=changes):
                self.assertEqual(probe.run(self.lock, f'print({json.dumps(data)!r})', 'raise AssertionError')[0], 'queued')
                self.assertFalse(self.lock.exists())

    def test_steamvr_reaper_is_exempt_but_games_and_unknowns_are_busy(self):
        proc = self.lock.parent / 'proc'
        pid = proc / '123'
        pid.mkdir(parents=True)
        (pid / 'comm').write_text('reaper\n')
        for app, busy in [('250820', False), ('1009850', False), ('620', True), ('', True)]:
            (pid / 'cmdline').write_bytes(f'reaper\0SteamLaunch\0AppId={app}\0--\0'.encode())
            self.assertEqual(probe.game_running(proc), busy)

    def test_state_change_during_a_check_defers_the_result(self):
        with patch.object(probe, 'ready', side_effect=[True, False]):
            self.assertEqual(probe.run(self.lock, '', 'print("ok")')[0], 'queued')
        self.assertFalse(self.lock.exists())

    def test_timeout_and_ssh_refusal_wait_but_bad_reply_never_passes(self):
        for reply, state in [(subprocess.TimeoutExpired('ssh', 75), 'queued'),
                             (subprocess.CompletedProcess([], 255), 'queued'),
                             (subprocess.CompletedProcess([], 0, 'garbage'), 'failed'),
                             (subprocess.CompletedProcess([], 0, '{"passed":1,"ok":1}'), 'failed')]:
            with patch.object(queue.subprocess, 'run', side_effect=[reply]):
                self.assertEqual(queue.dispatch('', '')[0], state)

    def test_status_check_uses_the_app_and_omits_private_fields(self):
        sample = {'os': {'build': '123'}, 'services': {'steamvr': True}, 'memory': {'free': 1},
                  'disk': {'home': {'free': 1}}, 'battery': {'percent': 90, 'status': 'Full'},
                  'games': [{'name': 'secret'}], 'ip': 'private'}
        def status(*, basic, system_only):
            self.assertTrue(system_only)
            self.assertTrue(basic)
            return sample
        code = queue.source('status')
        compile(code, '<status>', 'exec')
        self.assertIn('vrcmd', queue.smoke_preflight())
        output = io.StringIO()
        check = (queue.CHECKS / 'status.py').read_text()
        with patch.object(Path, 'read_text', return_value='BUILD_ID=123'), contextlib.redirect_stdout(output):
            exec(check, {'api': {'status': status}})
            self.assertEqual(output.getvalue(), 'SteamOS 123, battery 90% (Full)\n')
            for percent in (None, True, 19, 101):
                sample['battery']['percent'] = percent
                with self.assertRaises(SystemExit):
                    exec(check, {'api': {'status': status}})
            sample['battery']['percent'] = 90
            sample['os']['build'] = 'different'
            with self.assertRaises(SystemExit):
                exec(check, {'api': {'status': status}})

    def test_real_transport_program_with_fake_headset(self):
        def local(args, **kwargs):
            self.assertIn('StrictHostKeyChecking=yes', args)
            self.assertEqual(args[-1], 'python3 -I -')
            program = self.program(kwargs['input'].decode())
            # Windows lacks SIGHUP and uses backslashes in the lock path.
            program = "import signal\nif hasattr(signal, 'SIGHUP'): del signal.SIGHUP\n" + program
            kwargs['input'] = program.encode()
            return run([sys.executable, '-I', '-'], **kwargs)
        run = subprocess.run
        with patch.object(queue.subprocess, 'run', local):
            self.assertEqual(queue.dispatch('print("ok")', IDLE), ('passed', 'ok'))
        self.assertFalse(self.lock.exists())

    def program(self, code):
        return (code.replace("Path('/tmp/frame-test.lock')", f'Path({str(self.lock)!r})')
                .replace("Path('/proc')", f'Path({str(self.lock.parent)!r})'))

    def test_game_in_either_sample_defers_without_a_reaper(self):
        def page():
            return contextlib.nullcontext(client)
        client = unittest.mock.Mock()
        sensors = 'print(\'{"activity":3,"battery":[90],"proximity":[0]}\')'
        for apps, containers, expected in [
            ([620], b'', False), (None, b'', False), ([], b'lepton-steamlaunch-2812345678\n', False),
            ([250820, 1009850], b'', True), ([], b'other\n', True),
        ]:
            client.eval.return_value = apps
            with patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([], 0, containers)):
                state = idle.sample(sensors, lambda **kw: {'percent': 72.0}, page)
                self.assertEqual(state['idle'], expected)
            sample = f'print({json.dumps(state)!r})'
            with patch.object(probe, 'game_running', return_value=False):
                self.assertEqual(probe.ready(sample), expected)
                if not expected:
                    with patch.object(probe, 'capture', side_effect=[
                            subprocess.CompletedProcess([], 0, b'{"activity":3,"battery":[80],"proximity":[0],"idle":true}'),
                            subprocess.CompletedProcess([], 0, b'ok'),
                            subprocess.CompletedProcess([], 0, json.dumps(state).encode())]):
                        self.assertEqual(probe.run(self.lock, '', '')[0], 'queued')

    def test_real_preflight_ignores_peripherals_and_needs_headset_charge(self):
        root = self.lock.parent
        gauge = root / 'power/max1720x_bat_7-36'
        controller = root / 'power/controller'
        for directory, scope in ((gauge, 'System'), (controller, 'Device')):
            directory.mkdir(parents=True)
            (directory / 'type').write_text('Battery')
            (directory / 'scope').write_text(scope)
            (directory / 'present').write_text('1')
        iio = root / 'devices/iio-device0'
        iio.mkdir(parents=True)
        (iio / 'in_proximity_raw').write_text('0')
        # Feed only fixture paths and responses to the real assembled preflight.
        code = queue.smoke_preflight()
        stub = """
class Fake:
    def __enter__(self): return self
    def __exit__(self, *args): pass
    def eval(self, js): return []
steam['Page'] = Fake
def fake_run(args, **kwargs):
    if args[0] == 'podman': return subprocess.CompletedProcess(args, 0, b'')
    assert args[0].endswith('vrcmd')
    return subprocess.CompletedProcess(args, 0, '[{"operation":"status","activity_level":3}]')
subprocess.run = fake_run
"""
        code = (code.replace('print(json.dumps(sample(', stub + '\nprint(json.dumps(sample(')
                .replace('/sys/class/power_supply', root.as_posix() + '/power')
                .replace('/sys/bus/iio/devices', root.as_posix() + '/devices')
                .replace('iio:device*', 'iio-device*'))
        with patch.object(probe, 'game_running', return_value=False):
            (controller / 'capacity').write_text('85')
            self.assertFalse(probe.ready(code))
            (controller / 'capacity').write_text('12')
            (gauge / 'capacity').write_text('90')
            self.assertTrue(probe.ready(code))
            (controller / 'capacity').write_text('85')
            (gauge / 'scope').unlink()  # The known gauge needs no scope.
            self.assertTrue(probe.ready(code))
            (gauge / 'present').write_text('0')
            self.assertFalse(probe.ready(code))
            (controller / 'scope').write_text('Unknown')
            self.assertFalse(probe.ready(code))
            (controller / 'scope').unlink()
            self.assertFalse(probe.ready(code))
            (gauge / 'present').write_text('1')
            change = f"from pathlib import Path; Path({str(gauge / 'present')!r}).write_text('0')"
            self.assertEqual(probe.run(self.lock, code, change), ('queued', 'headset state changed'))
            (controller / 'scope').write_text('System')
            self.assertTrue(probe.ready(code))

    def test_non_utf8_diagnostics_and_malformed_output_are_terminal(self):
        with patch.object(probe, 'ready', return_value=True):
            bad = 'import sys; sys.stderr.buffer.write(bytes([255])); sys.exit(3)'
            self.assertEqual(probe.run(self.lock, '', bad), ('failed', 'check exited 3'))
            self.assertEqual(probe.run(self.lock, '', bad.replace('stderr', 'stdout').replace('exit(3)', 'exit(0)'))[0],
                             'failed')
        run = subprocess.run
        def local(args, **kwargs):
            return run([sys.executable, '-I', '-c', bad.replace('exit(3)', 'exit(255)')], **kwargs)
        with patch.object(queue.subprocess, 'run', local):
            self.assertEqual(queue.dispatch('', IDLE)[0], 'queued')

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux file size limits')
    def test_failed_token_write_leaves_no_lock(self):
        script = self.program(Path(probe.__file__).read_text()) + """
import resource
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))
""" + f"main({IDLE!r}, 'pass')"
        result = subprocess.run([sys.executable, '-I', '-'], input=script, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('File too large', result.stderr)
        self.assertFalse(self.lock.exists())

    @unittest.skipUnless(sys.platform.startswith('linux'), 'Linux process groups')
    def test_termination_and_timeout_drain_descendants_before_unlock(self):
        for reason in ('terminate', 'timeout'):
            with self.subTest(reason=reason):
                marker = self.lock.parent / reason
                task = f"""import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen([sys.executable, '-I', '-c', 'import time; time.sleep(15)'])
Path({str(marker)!r}).write_text(str(child.pid))
time.sleep(15)
"""
                program = self.program(Path(probe.__file__).read_text()).replace('capture(check, 25)', 'capture(check, 1.5)')
                program += f'\nmain({IDLE!r}, {task!r})'
                with subprocess.Popen([sys.executable, '-I', '-c', program], stdout=subprocess.PIPE) as process:
                    deadline = time.monotonic() + 8
                    while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                        time.sleep(.02)
                    self.assertTrue(marker.exists())
                    if reason == 'terminate':
                        process.send_signal(signal.SIGTERM)
                    stdout, _ = process.communicate(timeout=6)
                    self.assertEqual(json.loads(stdout)[0], 'queued' if reason == 'terminate' else 'failed')
                self.assertFalse(self.lock.exists())
                self.assertFalse(Path('/proc', marker.read_text()).exists())
