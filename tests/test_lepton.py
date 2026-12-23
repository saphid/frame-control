"""Exercise the shipped launcher and the evidence required for a Steam launch."""
import sandbox  # noqa: F401
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from apk_fixtures import apk, manifest
import frame_android as android
import frame_catalog
import frame_status
import server

PKG = 'org.example.launchcheck'


@unittest.skipUnless(sys.platform.startswith('linux'), 'Frame shell commands')
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.apps = self.home / '.local/share/Steam/steamapps'
        self.bin = self.home / 'bin'
        self.bin.mkdir()
        podman = self.bin / 'podman'
        podman.write_text('#!/bin/sh\nexit 0\n')
        podman.chmod(0o755)
        self.env = dict(os.environ, HOME=tmp.name, PATH=str(self.bin))

        def ssh(cmd, input=None, **kw):
            return subprocess.run(['/bin/sh', '-c', cmd], cwd=self.home, input=input, check=True,
                                  env=dict(self.env, PATH=str(self.bin) + ':/usr/bin:/bin'),
                                  text=True, capture_output=True, **kw).stdout
        remote = patch.object(android, 'ssh', side_effect=ssh)
        remote.start()
        self.addCleanup(remote.stop)

    def runtime(self, api, flags=4):
        release, appid, folder = (11, 3029110, 'Lepton') if api == 30 else (14, 5181730, 'Lepton 14')
        root = self.apps / 'common' / folder
        prop = root / 'images/rootfs/system/build.prop'
        prop.parent.mkdir(parents=True, exist_ok=True)
        prop.write_text(f'ro.build.version.sdk={api}\nro.build.version.release={release}\n'
                        'ro.product.cpu.abilist=arm64-v8a\nro.build.id=TEST\n')
        (self.apps / f'appmanifest_{appid}.acf').write_text(
            f'"appid" "{appid}"\n"StateFlags" "{flags}"\n"installdir" "{folder}"\n')
        exe = root / 'lepton'
        exe.write_text('''#!/bin/bash
set -eu
[[ "$PATH" == *"/usr/bin"* && "$1" == waitforexitandrun && "$2" == -- ]]
[[ "$3" == "$STEAM_COMPAT_INSTALL_PATH/app.apk" && -s "$3" ]]
[[ "$3" == "$HOME"/.local/share/Steam/steamapps/compatdata/*/frame-apk.*/app.apk ]]
[[ ! -e "$STEAM_COMPAT_INSTALL_PATH/lepton-show-flatscreen" ]]
echo "$0" > "$HOME/called"
''')
        exe.chmod(0o755)
        return prop

    def app(self, api=None):
        """An installed app, as Steam starts it."""
        folder = self.home / android.APPS_DIR / PKG
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy(android.LAUNCHER, folder / 'launch.sh')
        (folder / 'app.apk').write_bytes(b'apk')
        (folder / 'instance.id').write_text('2800000001')
        (folder / 'meta.json').write_text(json.dumps({'package': PKG, **({'lepton_api': api} if api else {})}, indent=1))
        return folder

    def start(self, folder):
        """The Lepton that the launcher started, or None and what it said."""
        called = self.home / 'called'
        called.unlink(missing_ok=True)
        run = subprocess.run(['/bin/bash', folder / 'launch.sh'], env=self.env, capture_output=True, text=True, timeout=30)
        return called.read_text().strip() if called.exists() else None, run.stderr

    def test_status_excludes_lepton_manifests_even_without_a_name(self):
        self.runtime(30)
        self.runtime(34)
        with (self.apps / 'appmanifest_5181730.acf').open('a') as f:
            f.write('"name" "Lepton 14"\n')
        (self.apps / 'appmanifest_3056000.acf').write_text('"appid" "3056000"\n')
        (self.apps / 'appmanifest_123.acf').write_text('"appid" "123"\n"name" "Lepton Quest"\n')
        (self.apps / 'appmanifest_456.acf').write_text('"appid" "456"\n')
        with patch.object(frame_status, 'STEAM', str(self.apps.parent)):
            self.assertEqual([g['name'] for g in frame_status.games()], ['456', 'Lepton Quest'])

    def test_exact_image_required_before_copy_and_again_at_launch(self):
        self.runtime(30)
        src = self.home / 'game.apk'
        src.write_bytes(apk({'AndroidManifest.xml': manifest(PKG, 0, 0, 32)}))
        with patch.object(android, '_copy') as copy:
            with self.assertRaisesRegex(android.FrameError, 'API 32.*Lepton 14 download missing'):
                android.install(str(src))
            props = self.runtime(34)
            correct = props.read_text()
            for good, bad in (('sdk=34', 'sdk=30'), ('release=14', 'release=11'), ('arm64-v8a', 'x86_64')):
                props.write_text(correct.replace(good, bad))
                with self.assertRaisesRegex(android.FrameError, 'unavailable'):
                    android.install(str(src))
            copy.assert_not_called()
        props.write_text(correct)
        plan = server.android_backup({'action': 'inspect', 'paths': [str(src)], 'checkRuntime': True})
        try:
            self.assertEqual(plan['plan']['runtime']['api'], 34)
        finally:
            server.android_backup({'action': 'discard', 'token': plan['token']})

        def copy(src, dest, **kw):
            shutil.copy(src, self.home / dest)
        with patch.object(android, '_copy', side_effect=copy), patch.object(android, 'shortcut_tool', return_value='42'), \
                patch.object(android.frame_artwork, 'prepare', return_value=({}, [])), \
                patch.object(android, 'apply_library', return_value={}):
            meta = android.install(str(src), flatscreen=False)
        self.assertEqual(meta['lepton_api'], 34)
        script = self.home / android.APPS_DIR / PKG / 'launch.sh'
        props.write_text(correct.replace('sdk=34', 'sdk=30'))
        self.assertNotEqual(subprocess.run(['/bin/bash', script], env=self.env, capture_output=True).returncode, 0)
        self.assertFalse((self.home / 'called').exists())
        props.write_text(correct)
        subprocess.run(['/bin/bash', script], check=True, env=self.env)
        self.assertEqual((self.home / 'called').read_text().strip(), str(self.apps / 'common/Lepton 14/lepton'))
        self.assertFalse(list(self.apps.glob('compatdata/*/frame-apk.*')))
        self.assertEqual(android.install_runtime({'package': PKG, 'min_sdk': 29}, None)['api'], 34)

    def test_missing_invalid_and_recovered_download(self):
        with self.assertRaisesRegex(android.FrameError, '3029110'):
            android.require_runtime(30)
        props = self.runtime(30)
        exe = props.parents[3] / 'lepton'
        exe.chmod(0o644)
        with self.assertRaisesRegex(android.FrameError, 'unavailable'):
            android.require_runtime(30)
        exe.chmod(0o755)
        self.assertEqual(android.require_runtime(30)['build'], 'TEST')

    def test_an_update_or_unreadable_details_stop_no_app(self):
        lepton = str(self.apps / 'common/Lepton/lepton')
        manifest_file = self.apps / 'appmanifest_3029110.acf'
        props = self.runtime(30)
        app, details = self.app(), props.read_text()

        def ready(state, starts=True):
            self.assertEqual(android.runtimes()[0]['state'], state)
            self.assertEqual(self.start(app)[0], lepton if starts else None)
            android.require_runtime(30, starting=True)
            if state != 'unavailable':
                android.require_runtime(30)
        for flags in (4, 6, 68, 518, 1030):  # downloading or waiting for an update, running
            self.runtime(30, flags)
            ready('ready')
        self.runtime(30, 1026)  # its first download: nothing to install for yet, but what's there still starts
        ready('unavailable')
        with self.assertRaisesRegex(android.Refused, 'Lepton 11 unavailable or incomplete'):
            android.require_runtime(30)
        self.runtime(30)
        props.write_text(details.replace('sdk=30', 'sdk=31'))
        ready('unavailable')
        props.write_text('ro.build.id=TEST\n')
        ready('unknown')
        props.unlink()
        ready('unknown')
        manifest_file.write_text('')
        ready('unknown')
        manifest_file.unlink()
        ready('unknown')
        props.write_text(details)
        ready('ready')
        (app / 'meta.json').unlink()
        ready('ready')
        # A runtime that's there for certain is still told from one that isn't.
        Path(lepton).unlink()
        self.assertEqual([r['state'] for r in android.runtimes()], ['missing', 'missing'])
        self.assertIn("isn't installed", self.start(app)[1])
        with self.assertRaisesRegex(android.Refused, 'download missing'):
            android.require_runtime(30, starting=True)

    def test_lepton_14_starts_during_an_update_or_when_its_details_moved(self):
        app = self.app(34)
        for change in (lambda: self.runtime(34, 1030), lambda: self.runtime(34).unlink()):
            change()
            self.assertEqual(self.start(app)[0], str(self.apps / 'common/Lepton 14/lepton'))
        self.runtime(34, 1026)
        self.assertIsNone(self.start(app)[0])
        manifest_file = self.apps / 'appmanifest_5181730.acf'
        manifest_file.unlink()
        self.assertEqual(android.runtimes()[1]['state'], 'missing')
        manifest_file.mkdir()  # can't be read
        self.assertEqual(android.require_runtime(34)['state'], 'unknown')

    def test_a_check_that_fails_on_the_headset_refuses_nothing(self):
        with patch.object(android, 'ssh', return_value='Welcome to SteamOS'):
            self.assertEqual(android.require_runtime(30)['state'], 'unknown')
        lost = android.frame_host.link_failure(android.FrameError('timed out talking to frame'))
        with patch.object(android, 'ssh', side_effect=lost), self.assertRaises(android.FrameError) as raised:
            android.check_runtime({'package': PKG, 'min_sdk': 32})
        self.assertIs(raised.exception, lost)

    def test_the_launcher_keeps_data_on_the_android_that_wrote_it(self):
        self.runtime(30)
        self.runtime(34)
        data = self.apps / 'compatdata/2800000001'
        (data / 'internal').mkdir(parents=True)
        started, said = self.start(self.app(34))
        self.assertIsNone(started)
        self.assertIn('Existing Lepton 11 data', said)
        self.assertFalse((data / '.frame-lepton14').exists())
        self.assertEqual(self.start(self.app())[0], str(self.apps / 'common/Lepton/lepton'))
        (data / '.frame-lepton14').touch()
        started, said = self.start(self.app())
        self.assertIsNone(started)
        self.assertIn('Existing Lepton 14 data', said)
        self.assertEqual(self.start(self.app(34))[0], str(self.apps / 'common/Lepton 14/lepton'))

    def test_a_killed_launchers_apk_goes_at_the_next_start_unless_it_may_be_in_use(self):
        self.runtime(30)
        app = self.app()
        data = self.apps / 'compatdata/2800000001'
        old = data / 'frame-apk.leftover'
        podman = self.bin / 'podman'

        def leftover():
            old.mkdir(parents=True, exist_ok=True)
            (old / 'app.apk').write_bytes(b'old version')
        # What podman says of the container, then whether the folder may go.
        for says, goes in (('exit 0', True), ('echo exited', True), ('echo running', False), ('echo paused', False),
                           ('exit 125', False)):
            leftover()
            podman.write_text(f'#!/bin/sh\n[ "$1" = ps ] || exit 0\n{says}\n')
            self.assertTrue(self.start(app)[0])
            self.assertEqual(old.exists(), not goes, says)
        podman.write_text('#!/bin/sh\nexit 0\n')
        # A Lepton that outlived its launcher names the folder, or the container that it's making.
        for named in (f'{old}/app.apk', 'lepton-steamlaunch-2800000001'):
            leftover()
            lepton = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)', named])
            try:
                self.assertTrue(self.start(app)[0])
                self.assertTrue((old / 'app.apk').exists(), named)
            finally:
                lepton.kill()
                lepton.wait()
        self.assertTrue(self.start(app)[0])
        self.assertEqual(list(data.glob('frame-apk.*')), [])

    def test_a_running_launchers_apk_is_left_alone(self):
        props = self.runtime(30)
        lepton = props.parents[3] / 'lepton'
        lepton.write_text('#!/bin/bash\necho "$3" > "$HOME/running"\nexec sleep 60\n')
        app = self.app()
        first = subprocess.Popen(['/bin/bash', app / 'launch.sh'], env=self.env, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 10
            while not (self.home / 'running').exists() and time.monotonic() < deadline:
                time.sleep(.02)
            staged = Path((self.home / 'running').read_text().strip())
            self.assertIn('already running', self.start(app)[1])
            self.assertTrue(staged.exists())
        finally:
            first.send_signal(signal.SIGTERM)
            first.wait(10)
        self.assertFalse(staged.parent.exists())

    def test_no_automatic_data_migration_or_bypass(self):
        self.runtime(34)
        info = {'package': PKG, 'min_sdk': 32}
        with self.assertRaisesRegex(android.FrameError, 'different Lepton'):
            android.install_runtime(info, {'instance': 1})
        for extra, error in [({'min_sdk': 35}, 'API 35'), ({'abis': ['x86']}, 'arm64'),
                             ({'required_features': ['android.hardware.nfc']}, 'NFC'),
                             ({'split_required': True}, 'split APKs')]:
            with self.assertRaisesRegex(android.FrameError, error):
                android.check_installable({**info, **extra}, connected=True)


class ProbeTests(unittest.TestCase):
    """A launch check against a made-up headset and clock: what Android answers depends on when it's asked."""

    def setUp(self):
        self.meta = android._clean_meta(dict(package=PKG, version='1', version_code=7, instance=123, shortcut=42))
        self.ctr = 'lepton-steamlaunch-123'
        folder = f'/home/test/Applications/Android/{PKG}'
        self.link = dict(appid=42, exe=folder + '/launch.sh', start_dir=folder)
        self.steam = lambda: json.dumps([self.link])
        self.now, self.started, self.launches, self.stages = 0, None, [], []
        # Seconds after Steam was asked: the container is up, Android has started, installed the app, opened it.
        self.up, self.booted, self.installed, self.opened, self.gone = 3, 10, 14, 16, None
        self.sdk, self.code, self.activity, self.busy = 30, 7, PKG + '/.Main', ()
        self.cut, self.launcher = (), 'launch.sh'  # when Android's answer breaks off; what grep finds

        def ssh(cmd, input=None, timeout=120):
            self.now += .3
            if cmd.startswith('if test -x '):
                return '/home/test'
            if cmd.startswith('steam steam://'):
                self.launches.append(cmd.split()[1])
                self.started = self.now
                return ''
            since = -1 if self.started is None else self.now - self.started
            running = since >= self.up and (self.gone is None or since < self.gone)
            if cmd.startswith('podman ps '):
                return f'{self.ctr} 5556\n' if running else ''
            if cmd.startswith('grep -l frame-apk '):
                return self.launcher
            self.assertIn(f'podman exec {self.ctr} ', cmd)
            if any(a <= since < b for a, b in self.busy):
                self.now += timeout
                raise android.frame_host.link_failure(android.FrameError('timed out talking to frame'))
            if not running or since < self.booted:
                return ''
            out = f'{self.sdk}\n'
            if since >= self.installed:
                out += f'  Package [{PKG}] (a):\n    versionCode={self.code} minSdk=30\n'
            if since >= self.opened:
                out += f'  mResumedActivity: ActivityRecord{{abc u0 {self.activity} t1}}\n'
            return f'{self.sdk}\n' if any(a <= since < b for a, b in self.cut) else out + 'answered\n'
        clock = type('Clock', (), {'monotonic': staticmethod(lambda: self.now), 'time': staticmethod(lambda: self.now),
                                   'sleep': staticmethod(lambda s: setattr(self, 'now', self.now + s))})
        self.rows = [{'name': 'Lepton 11', 'appid': 3029110, 'api': 30, 'state': 'ready'},
                     {'name': 'Lepton 14', 'appid': 5181730, 'api': 34, 'state': 'ready'}]
        for name, new in [('ssh', ssh), ('time', clock), ('_meta_or_fail', lambda pkg: self.meta),
                          ('shortcut_tool', lambda cmd: self.steam()), ('runtimes', lambda: self.rows)]:
            p = patch.object(android, name, new)
            p.start()
            self.addCleanup(p.stop)

    def probe(self, **times):
        vars(self).update(times, now=0, started=None, stages=[])
        return android.probe(PKG, progress=self.stages.append)

    def test_steam_target_and_fresh_instance_required(self):
        for key in ('exe', 'start_dir', 'appid'):
            with patch.dict(self.link, {key: 'other'}), self.assertRaisesRegex(android.FrameError, 'shortcut'):
                self.probe()
        for nothing in ('null', '[]'):
            self.steam = lambda: nothing
            with self.assertRaisesRegex(android.FrameError, 'Open Steam'):
                self.probe()
        self.steam = lambda: json.dumps([self.link])
        self.now, self.started = 60, 0
        with self.assertRaisesRegex(android.FrameError, 'already running'):
            android.probe(PKG)
        self.assertEqual(self.launches, [])

    def test_open_goes_ahead_when_steam_gives_no_details(self):
        def broken():
            raise android.FrameError('JS error: SteamClient is not defined')
        for answer in (lambda: json.dumps([dict(self.link, exe='', start_dir='')]), lambda: 'null', lambda: '[]', broken):
            self.launches, self.steam = [], answer
            android.launch(PKG)
            self.assertEqual(self.launches, [f'steam://rungameid/{android.game_id(42)}'])
        self.steam = lambda: json.dumps([dict(self.link, exe='', start_dir='')])
        self.assertEqual(self.probe()['result'], 'runs')
        self.launches, self.steam = [], lambda: json.dumps([dict(self.link, appid=43)])
        with self.assertRaisesRegex(android.Refused, 'shortcut missing'):
            android.launch(PKG)
        self.assertEqual(self.launches, [])

    def test_slow_starts_run_and_say_what_is_awaited(self):
        for times in ({}, dict(booted=30, installed=36, opened=40), dict(booted=12, installed=45, opened=50),
                      dict(booted=140, installed=220, opened=230),
                      dict(booted=30, installed=36, opened=40, busy=[(0, 30)])):
            with self.subTest(times):
                result = self.probe(**dict(dict(booted=10, installed=14, opened=16, busy=()), **times))
                self.assertEqual((result['result'], result['detail']), ('runs', ''))
                self.assertIn('version code 7', result['install'])
        self.assertEqual(set(self.launches), {f'steam://rungameid/{android.game_id(42)}'})
        self.probe(booted=30, installed=36, opened=40, busy=())
        self.assertEqual([s.split('. ')[0] for s in self.stages], [
            'Checking the Steam shortcut', 'Waiting for Steam to start Lepton', 'Waiting for Android to start',
            'Waiting for Android to install the app', 'Waiting for the app to open', 'The app is open'])

    def test_a_test_ends_in_time_and_blames_what_it_waited_for(self):
        never = 10 ** 6
        for times, detail, limit in (
                (dict(up=never), 'Steam did not start Lepton', 100),
                (dict(booted=never), 'Android did not finish starting', 370),
                (dict(busy=[(0, never)]), 'Android did not finish starting', 370),
                (dict(installed=never, opened=never), 'did not confirm version code 7', 370),
                (dict(opened=never), 'no foreground activity', 370),
                (dict(gone=12), 'Lepton stopped before the app opened', 30)):
            with self.subTest(times):
                result = self.probe(**dict(dict(up=3, booted=10, installed=14, opened=16, busy=(), gone=None), **times))
                self.assertEqual(result['result'], 'instance_failed')
                self.assertIn(detail, result['detail'])
                if 'up' not in times:
                    self.assertNotIn('reinstall', result['detail'].lower())
                self.assertLess(self.now, limit)

    def test_a_launcher_from_before_is_named_when_android_never_gets_the_app(self):
        never = 10 ** 6
        self.assertIn('Reinstall the APK to refresh it', self.probe(launcher='', installed=never, opened=never)['detail'])
        self.assertNotIn('Reinstall', self.probe(installed=14)['detail'])  # Android has it

    def test_a_test_can_be_stopped(self):
        class Stopped(Exception):
            pass

        def pause(seconds):
            android.time.sleep(seconds)
            if self.now > at:
                raise Stopped
        for at in (1, 8, 25):  # waiting for Steam, for Android, and while it must stay open
            self.now, self.started = 0, None
            with self.subTest(at), self.assertRaises(Stopped):
                android.probe(PKG, pause=pause)
            self.assertLess(self.now, at + 25)

    def test_a_lost_headset_is_not_a_busy_android(self):
        def lost(cmd, input=None, timeout=120):
            self.now += 8
            raise android.frame_host.link_failure(android.FrameError('ssh: connect to host frame port 22: No route to host'))
        def progress(stage):
            if stage == 'Waiting for Android to start':
                android.ssh = lost  # put back when the test's patch ends
        with self.assertRaisesRegex(android.FrameError, 'No route'):
            android.probe(PKG, progress=progress)
        self.assertLess(self.now, 40)

    def test_install_and_foreground_must_both_match_then_retry(self):
        for wrong, installed in [(dict(activity='x.' + PKG + '/.Main'), True), (dict(code=6), False), (dict(sdk=34), False)]:
            result = self.probe(**dict(dict(activity=PKG + '/.Main', code=7, sdk=30), **wrong))
            self.assertEqual(result['result'], 'instance_failed')
            self.assertEqual('version code 7' in result['install'], installed)
        self.assertEqual(self.probe(sdk=30)['result'], 'runs')

    def test_lost_foreground_is_not_a_success_or_a_crash_report(self):
        with patch.object(frame_catalog, 'add_report') as report:
            self.gone = 30
            result = frame_catalog.probe_and_report(PKG)
        self.assertIn('left the foreground', result['launch'])
        report.assert_not_called()

    def test_an_android_that_stops_answering_did_not_leave_the_foreground(self):
        result = self.probe(busy=[(20, 10 ** 6)])
        self.assertIn('stopped answering', result['launch'])
        self.assertEqual(self.probe(busy=[(20, 45)])['result'], 'runs')
        self.assertEqual(self.probe(busy=(), cut=[(20, 45)])['result'], 'runs')
        self.assertIn('stopped answering', self.probe(cut=[(20, 10 ** 6)])['launch'])

    def test_only_a_lepton_11_success_becomes_a_compatibility_report(self):
        with patch.object(frame_catalog, 'add_report') as report:
            self.meta['lepton_api'] = self.sdk = 34
            self.assertEqual(frame_catalog.probe_and_report(PKG)['result'], 'runs')
            report.assert_not_called()
            self.meta['lepton_api'] = self.sdk = 30
            self.started = None
            frame_catalog.probe_and_report(PKG)
            report.assert_called_once()
            self.assertEqual(report.call_args[1]['result'], 'runs')

    def test_the_page_follows_a_test_as_a_job(self):
        with patch.object(server, 'ensure_master'), patch.object(frame_catalog, 'add_report'), \
                patch.object(server, 'start_job') as start:
            server.android({'action': 'probe', 'package': PKG})
            (label, work), options = start.call_args
            self.assertEqual(self.launches, [])  # the request itself doesn't wait
            done = work(lambda stage: self.stages.append(stage), type('Cancel', (), {'wait': android.time.sleep}))
        self.assertEqual((label, options), (f'Test {PKG}', {'progress': True, 'cancellable': True}))
        self.assertEqual(done['probe']['result'], 'runs')
        self.assertIn('Waiting for Android to start', self.stages)
