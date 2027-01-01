"""Automatic Android updates with temporary files, simulated sources and no headset."""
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

    def test_release_tag_selects_only_the_official_beta(self):
        repo = 'pingdotgg/t3code'
        filename = 't3code-android-beta-2.6.3-884.apk'
        asset = dict(name=filename, state='uploaded', size=123, digest='sha256:'+OLD,
                     browser_download_url=f'https://github.com/{repo}/releases/download/android-beta-884/{filename}')
        with mock.patch.object(updates.github,'_curated',return_value=[]), \
                mock.patch.object(updates.github,'_api',side_effect=[
                    [{'ref':'refs/tags/android-beta-884'},{'ref':'refs/tags/android-internal-890'}],
                    dict(tag_name='android-beta-884', draft=False, assets=[asset])]):
            releases = list(updates.github_versions({}, {updates.T3:dict(code=884)}, []))
            self.assertEqual(releases[0][1][0]['sha256'], OLD)
            self.assertEqual(releases[0][1][0]['version_code'], 884)
