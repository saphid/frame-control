"""Verified Android updates with temporary files, simulated sources and no headset."""
import sandbox  # noqa: F401
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'ui'))
import frame_apk_updates as updates  # noqa: E402
from apk_sources import fdroid  # noqa: E402

PKG = 'org.example.reader'
OLD = hashlib.sha256(b'old').hexdigest()
NEW = hashlib.sha256(b'new').hexdigest()
SIGNER = '1' * 64
SOURCE = dict(id='fdroid', name='F-Droid', enabled=True, kind='fdroid', fingerprint='2' * 64)
FIRST = dict(version_code=1, version='1.0', sha256=OLD, signers=[SIGNER])
SECOND = dict(version_code=2, version='2.0', sha256=NEW, signers=[SIGNER])
ROW = dict(package=PKG, size=3, instance=87, shortcut=986, version='1.0', code=1)
FEED = (SOURCE, PKG, [SECOND, FIRST])


class Selection(unittest.TestCase):
    def test_old_cache_still_browses_offline_but_needs_refresh_for_updates(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / 'fdroid.json'
            source = dict(SOURCE, url='https://example.org/repo/')
            fdroid._write(cache, dict(version=3, url=source['url'], fingerprint=source['fingerprint'],
                                      apps={PKG:dict(name='Reader', versions=[FIRST])}))
            with mock.patch.object(fdroid, '_stale', set()), mock.patch.object(fdroid.frame_host, 'cache_dir', return_value=cache), \
                    mock.patch.object(fdroid, '_refresh_later') as refresh:
                self.assertIn(PKG, fdroid.lookup(source, [PKG]))
                self.assertIn(PKG, fdroid._load(source)[0])
                refresh.assert_called_once()
                with mock.patch.object(updates.search, 'registry', return_value=([(fdroid,source)],[])), \
                        mock.patch.object(fdroid, '_fetch', side_effect=OSError('offline')):
                    problems = []
                    self.assertEqual(list(updates.catalogs({PKG:ROW},problems)), [])
                    self.assertEqual(problems, ['F-Droid'])

    def test_inventory_uses_stdin_and_publish_fits_windows_ssh_budget(self):
        with mock.patch.object(updates.android, 'ssh', return_value='{}') as read:
            updates.remote('fingerprint', ['org.example.' + 'a'*160] * 500)
            self.assertEqual(read.call_args.args, ('python3 -',))
            self.assertGreater(len(read.call_args.kwargs['input']), 32767)
        payload = dict(ROW, old=OLD, new=NEW, launcher=OLD, launcher_text=Path(updates.android.LAUNCHER).read_text())
        with mock.patch.object(updates.transport, '_stream', return_value=b'"updated"') as send:
            updates.remote('publish', payload, io.BytesIO())
            command = send.call_args.args[0]
            self.assertLess(len(subprocess.list2cmdline(['ssh', 'frame', command])), 16384)
            with self.assertRaises(ValueError):
                updates.remote('publish', dict(payload, version='x'*32768), io.BytesIO())
            send.assert_called_once()

    def test_unknown_apk_never_matches_by_package_alone(self):
        with mock.patch.object(updates, 'remote', return_value={PKG:'f'*64}):
            self.assertEqual(updates.matches({PKG:ROW}, [FEED]), {})

    def test_stable_apk_stays_stable(self):
        feeds = [(SOURCE, PKG, [dict(SECOND, channels=['Beta']), FIRST])]
        with mock.patch.object(updates, 'remote', return_value={PKG:OLD}):
            match = updates.matches({PKG:ROW}, feeds)[PKG][0]
        self.assertEqual(match[3], FIRST)

    def test_check_does_not_write_and_duplicate_matches_are_manual(self):
        def remote(action, *args):
            if action == 'inventory':
                return [ROW]
            self.assertEqual(action, 'fingerprint')
            return {PKG:OLD}
        with mock.patch.object(updates, 'remote', side_effect=remote), mock.patch.object(updates, 'acquire') as get:
            for feeds, status in [([FEED], 'available'), ([FEED, FEED], 'manual')]:
                with mock.patch.object(updates, 'catalogs', return_value=feeds):
                    self.assertEqual(updates.check()['rows'][0]['status'], status)
            get.assert_not_called()

    def test_signed_repository_must_keep_publisher(self):
        bad = dict(SECOND, signers=['b' * 64])
        with mock.patch.object(updates, 'acquire') as get:
            result = updates.update_one(ROW, (SOURCE,PKG,FIRST,bad), lambda _: True)
            self.assertEqual(result['status'], 'manual')
            get.assert_not_called()

    def test_github_matches_the_installed_release_and_checks_both_signers(self):
        from apk_fixtures import apk
        repo = 'example/Reader'
        source = dict(id='github', kind='github', name='GitHub releases', enabled=True)
        payloads = {}
        versions = []
        for code in (2, 1):
            url = f'https://github.com/{repo}/releases/download/v{code}/reader.apk'
            data = apk({'AndroidManifest.xml': str(code).encode()})
            payloads[url] = data
            versions.append(dict(url=url, version=str(code), size=len(data), version_code=None,
                                 sha256=hashlib.sha256(data).hexdigest()))
        new, old = versions
        row = dict(ROW, size=old['size'])
        with mock.patch.object(updates, 'remote', return_value={PKG:old['sha256']}):
            matches = updates.matches({PKG:row}, [(source,repo,versions)])
        self.assertEqual(matches[PKG], [(source,repo,old,new)])

        def download(url, *args, **kw):
            return io.BytesIO(payloads[url])

        def info(path):
            code = 1 if Path(path).read_bytes() == payloads[old['url']] else 2
            return dict(package=PKG, version=str(code), version_code=code, launchable=True)

        def signed(cert):
            return subprocess.CompletedProcess([], 0, f'V2 Signer: certificate SHA-256 digest: {cert}\n')

        with mock.patch.object(updates._web, 'open_url', side_effect=download), \
                mock.patch.object(updates.android, 'apk_info', side_effect=info), \
                mock.patch.object(updates, 'signer_tool', return_value='apksigner'), \
                mock.patch.object(subprocess, 'run', side_effect=[signed(SIGNER), signed(SIGNER),
                                                                 signed(SIGNER), signed(NEW)]) as verify, \
                updates.acquire(source, repo, new) as path:
            plan = updates.verified_plan(row, source, repo, old, new, path)
            self.assertEqual((plan['from_code'], plan['code']), (1,2))
            files = [Path(c.args[0][-1]).stem for c in verify.call_args_list]
            self.assertEqual(files, [old['sha256'], new['sha256']])
            with self.assertRaisesRegex(ValueError, 'Publisher certificate changed'):
                updates.verified_plan(row, source, repo, old, new, path)

    def test_api_30_apksigner_versions_and_source_stamp(self):
        for label in ('Signer #1', 'V2 Signer:', 'V3.0 Signer:'):
            output = f'{label} certificate SHA-256 digest: {SIGNER}\nSource Stamp Signer: certificate SHA-256 digest: {OLD}\n'
            with mock.patch.object(updates, 'signer_tool', return_value='apksigner'), \
                    mock.patch.object(subprocess, 'run', return_value=subprocess.CompletedProcess([],0,output)):
                self.assertEqual(updates.certificate('test.apk'), SIGNER)

    def test_real_download_is_rechecked_before_publish(self):
        for changes in [dict(package='org.other.app'), dict(version_code=1), dict(launchable=False),
                        dict(split='feature'),dict(min_sdk=32),dict(abis=['x86_64'])]:
            info = dict(package=PKG, version_code=2, version='2.0', launchable=True)
            info.update(changes)
            with self.subTest(changes=changes), mock.patch.object(updates.android, 'apk_info', return_value=info):
                with self.assertRaises((ValueError,updates.android.FrameError)):
                    updates.verified_plan(ROW, SOURCE, PKG, FIRST, SECOND, 'unused')

    def test_source_disabled_during_download(self):
        with mock.patch.object(updates.android, 'running_instances', return_value={}), \
                mock.patch.object(updates,'acquire',return_value=contextlib.nullcontext('fixture.apk')), \
                mock.patch.object(updates,'verified_plan',return_value={}), \
                mock.patch.object(updates.search,'resolve',return_value=(fdroid,dict(SOURCE,enabled=False))), \
                mock.patch.object(updates,'remote') as send:
            with self.assertRaisesRegex(updates.SourceError, 'Source disabled'):
                updates.update_one(ROW, (SOURCE,PKG,FIRST,SECOND), lambda _:True)
        send.assert_not_called()


@unittest.skipUnless(sys.platform.startswith('linux'), 'Linux Frame filesystem semantics')
class Publication(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location('update_apk', updates.REMOTE)
        self.device = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.device)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.device.ROOT = Path(tmp.name)
        self.app = self.device.ROOT / PKG
        self.app.mkdir()
        self.meta = dict(ROW, version_code=1, artwork={'grid':'cover'}, flatscreen=True)
        for name,data in [('meta.json',json.dumps(self.meta)),('app.apk','old'),('instance.id','87'),
                          ('shortcut.id','986'),('launch.sh','flock launch.lock'),('launch.lock','')]:
            (self.app/name).write_text(data)
        self.plan = dict(ROW, launcher=self.device.sha(self.app/'launch.sh'), old=OLD, new=NEW,
                         code=2, version='2.0', from_code=1, bytes=3)
        running = mock.patch.object(self.device,'stopped',return_value=True)
        self.stopped = running.start()
        self.addCleanup(running.stop)

    def test_install_preserves_original_and_metadata(self):
        self.assertEqual(self.device.publish(self.plan,io.BytesIO(b'new')), 'updated')
        self.assertEqual((self.app/'app.apk').read_bytes(), b'new')
        self.assertEqual((self.app/'.fc-updates/previous.apk').read_bytes(), b'old')
        new = json.loads((self.app/'meta.json').read_text())
        self.assertEqual(new['version_code'],2)
        for field in ('instance','package','artwork','shortcut'):
            self.assertEqual(new[field],self.meta[field])
        with self.assertRaises(ValueError):
            self.device.publish(self.plan,io.BytesIO(b'new'))

    def test_corruption_races_and_running_apps_are_refused(self):
        for plan, data in [(self.plan,b'bad'),(self.plan,b'n'),(dict(self.plan,instance=89),b'new'),
                           (dict(self.plan,old=NEW),b'new'),(dict(self.plan,code=1),b'new')]:
            with self.assertRaises(ValueError):
                self.device.publish(plan,io.BytesIO(data))
        self.stopped.side_effect = [True,False]
        with self.assertRaisesRegex(ValueError,'running'):
            self.device.publish(self.plan,io.BytesIO(b'new'))
        self.assertEqual((self.app/'app.apk').read_bytes(),b'old')

    def test_launch_lock_and_pending_repairs(self):
        import fcntl
        with (self.app/'launch.lock').open() as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            with self.assertRaisesRegex(ValueError,'running'):
                self.device.publish(self.plan,io.BytesIO(b'new'))
        (self.app/'.frame-update-backup').mkdir()
        with self.assertRaisesRegex(ValueError,'recovery'):
            self.device.publish(self.plan,io.BytesIO(b'new'))

    def test_pending_metadata_is_recoverable(self):
        real = self.device.save
        def save(path,value):
            if path.name == 'meta.json':
                raise OSError('disk full')
            real(path,value)
        with mock.patch.object(self.device,'save',side_effect=save), self.assertRaises(OSError):
            self.device.publish(self.plan,io.BytesIO(b'new'))
        self.device.publish(dict(self.plan,recover=True),io.BytesIO())
        self.assertEqual(json.loads((self.app/'meta.json').read_text())['version_code'],2)
        self.assertFalse((self.app/'.fc-updates/pending.json').exists())

    def test_patch_and_expansion_data_are_manual(self):
        (self.app/'.frame-has-obb').touch()
        self.assertIn('game data',self.device.inventory()[0]['reason'])
        (self.app/'.frame-has-obb').unlink()
        (self.app/'meta.json').write_text(json.dumps(dict(self.meta,patched=['openxr-compat'])))
        self.assertIn('Modified', self.device.inventory()[0]['reason'])

    def test_old_obb_import_behind_lepton_link_stays_manual(self):
        home = self.device.ROOT
        data = home / '.local/share/Steam/steamapps/compatdata/87'
        link = data / 'external/Android/obb' / PKG
        link.parent.mkdir(parents=True)
        link.symlink_to('/data/app/~~example/org.example.reader-abcd')
        overlay = data / 'baked/app_overlay'
        overlay.mkdir(parents=True)
        with mock.patch.object(Path, 'home', return_value=home):
            self.assertNotIn('reason', self.device.inventory()[0])
            (overlay / 'main.1.org.example.reader.obb').touch()
            self.assertEqual(self.device.inventory()[0]['reason'], 'Separate game data')
            with self.assertRaisesRegex(ValueError, 'Separate game data'):
                self.device.publish(self.plan, io.BytesIO(b'new'))
        self.assertEqual((self.app / 'app.apk').read_bytes(), b'old')

    def test_legacy_launcher_preserved_when_migrating_to_lock(self):
        launcher = self.app / 'launch.sh'
        launcher.write_text('legacy')
        old = self.device.sha(launcher)
        text = Path(updates.android.LAUNCHER).read_text()
        with mock.patch.object(self.device, 'LEGACY', {old}):
            self.device.publish(dict(self.plan, launcher=old, launcher_text=text), io.BytesIO(b'new'))
        self.assertEqual((self.app/'.fc-updates/previous.sh').read_text(), 'legacy')
        self.assertIn('flock -n 9', launcher.read_text())
        self.assertTrue(os.access(launcher, os.X_OK))


class Preferences(unittest.TestCase):
    def setUp(self):
        self.policy = updates.UpdatePolicy()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        data = mock.patch.dict(os.environ, FRAME_CONTROL_DATA_DIR=tmp.name)
        data.start()
        self.addCleanup(data.stop)

    def test_disabled_default_device_isolation_and_once_daily(self):
        policy = self.policy
        self.assertFalse(policy.due('a'))
        policy.settings('a',True)
        self.assertFalse(policy.due('b'))
        self.assertTrue(policy.due('a'))
        self.assertFalse(policy.due('a'))
        now = int(updates.time.time())
        with mock.patch.object(updates,'check',return_value=dict(rows=[], checked=now, problems=[])):
            policy.run('a','automatic',None)
        with mock.patch.object(updates.time,'time',return_value=now+3600):
            self.assertFalse(policy.due('a'))
        with mock.patch.object(updates.time,'time',return_value=now+86401):
            self.assertTrue(policy.due('a'))

    def test_only_an_included_busy_app_can_trigger_an_early_retry(self):
        p = self.policy
        p.settings('a', True)
        report = dict(rows=[dict(ROW, status='busy')], checked=int(updates.time.time()), problems=[])
        with mock.patch.object(updates, 'check', return_value=report):
            p.run('a', 'automatic', None)
        self.assertFalse(p.due('a', [dict(ROW, running=True)]))
        closed = [dict(ROW, running=False)]
        p.settings('a', False, PKG)
        self.assertFalse(p.due('a', closed))
        p.settings('a', True, PKG)
        self.assertTrue(p.due('a', closed))
        self.assertFalse(p.due('a', closed))

    def test_recovery_finishes_only_the_selected_interrupted_update(self):
        row = dict(ROW, pending=True)
        with mock.patch.object(updates, 'catalogs', return_value=[]), \
                mock.patch.object(updates, 'remote', side_effect=[
                    [row, dict(row, package='org.example.other')], 'recovered']) as remote:
            result = self.policy.run('a', 'recover', lambda *args: None, PKG)
        self.assertEqual(remote.call_args_list, [mock.call('inventory'), mock.call('publish', dict(row, recover=True))])
        self.assertEqual([r['status'] for r in result['updates']['rows']], ['recovered', 'unfinished'])

    def test_paused_apps_and_queued_changes(self):
        policy = self.policy
        policy.settings('a', True)
        policy.settings('a', False, PKG)
        def scan(allowed, report):
            self.assertFalse(allowed(ROW))
            self.assertTrue(allowed(dict(package='org.example.new')))
            policy.settings('a', False)
            self.assertFalse(allowed(dict(package='org.example.new')))
            return dict(rows=[], checked=123, problems=[])
        with mock.patch.object(updates, 'check', side_effect=scan) as check:
            policy.run('a', 'automatic', None)
            policy.run('a', 'automatic', None)
            check.assert_called_once()
        self.assertFalse(policy.state('a')['enabled'])

    def test_manual_request_does_not_follow_a_different_release(self):
        def scan(allowed, report):
            self.assertFalse(allowed(dict(ROW,digest=OLD)))
            self.assertTrue(allowed(dict(ROW,digest=NEW)))
            self.assertFalse(allowed(dict(ROW,package='org.other.app',digest=NEW)))
            return dict(rows=[dict(ROW,status='updated')], checked=123, problems=[])
        with mock.patch.object(updates,'check',side_effect=scan):
            self.policy.run('a','install',None,PKG,NEW)


class ServerIntegration(unittest.TestCase):
    def test_settings_reject_malformed_options_and_install_needs_a_digest(self):
        import server
        with mock.patch.object(server,'queue_job') as queue:
            with self.assertRaises(ValueError):
                server.android_updates(dict(action='settings',enabled='true'))
            for body in [dict(action='install',package=PKG),dict(action='automatic'),
                         dict(action='install',package='../outside',digest=NEW)]:
                with self.assertRaises(server.Failure):
                    server.android_updates(body)
            queue.assert_not_called()

    def test_no_duplicate_checks_during_a_long_download(self):
        import server
        with mock.patch.object(server.apk_updates,'due',return_value=True), \
                mock.patch.object(server,'_android_update_jobs',{}), \
                mock.patch.object(server,'_jobs',{'test':{'done':False}}), \
                mock.patch.object(server,'queue_job',return_value={'job':'test'}) as queue:
            server.maybe_update_android('selected')
            server.maybe_update_android('selected')
            queue.assert_called_once()
