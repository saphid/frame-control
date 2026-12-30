"""Imported APK updates with a synthetic headset and a local F-Droid index."""
import sandbox  # noqa: F401
import contextlib
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_frame_existing import make_synthetic_headset, snapshot_tree, apk_fixtures, build_shortcuts_vdf
import frame_android
import frame_existing
import frame_import_update
import frame_host
import server
from apk_sources import fdroid


@unittest.skipIf(os.name == 'nt', 'POSIX headset filesystem')
class ImportedUpdate(unittest.TestCase):
    package = 'org.external.vrgame'

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.hs = make_synthetic_headset(self.root / 'device')
        self.home = self.hs['home']
        self.folder = self.home / 'Applications/Android' / self.package
        self.apk = self.folder / 'app.apk'
        self.old = self.apk.read_bytes()
        self.new = self.root / 'new.apk'
        manifest = apk_fixtures.manifest(self.package, 0x7f010000, 0x7f010001, 29, version_code=211)
        self.new.write_bytes(apk_fixtures.apk({'AndroidManifest.xml': manifest}))
        versions = {str(code): dict(
            manifest=dict(versionCode=code, versionName=str(code), signer={'sha256': ['a' * 64]}),
            file=dict(name=f'/{code}.apk', sha256=hashlib.sha256(data).hexdigest()))
            for code, data in [(210, self.old), (211, self.new.read_bytes())]}
        raw = self.root / 'index.json'
        raw.write_text(json.dumps({'packages': {self.package: {'versions': versions}}}))
        apps = fdroid._reduce(raw, {'id': 'fdroid', 'url': 'https://example.invalid/'})
        self.records = apps[self.package]['versions']
        self.account = '111111'
        self.live_shortcuts = []
        self.device = 'unit-a'
        self.before_publish = lambda stream: None
        self.addCleanup(frame_import_update.clear_plans)
        self.addCleanup(frame_existing.clear_scans)
        self.patch(mock.patch.dict(os.environ, FRAME_CONTROL_DATA_DIR=str(self.root / 'data')))
        self.patch(mock.patch.object(server, 'ensure_master'))
        self.patch(mock.patch.object(server, '_active_device_id', side_effect=lambda: self.device))
        self.patch(mock.patch.object(frame_android, 'ssh_route', return_value=contextlib.nullcontext(('unit-a', []))))
        self.patch(mock.patch.object(frame_host, 'run_ssh', side_effect=self.transport))
        # Redirect identity reads before compression so the actual loader runs.
        self.patch(mock.patch.object(frame_import_update, '_REMOTE', self.synthetic(frame_import_update._REMOTE)))
        self.patch(mock.patch.object(frame_host, 'cache_dir', side_effect=lambda *p: self.root.joinpath('cache', *p)))
        self.index = self.patch(mock.patch.object(fdroid, '_load', return_value=(apps, fdroid.FDROID_PIN)))
        self.download = self.patch(mock.patch.object(fdroid, '_fetch', side_effect=self.fetch))
        scan = server.imported_action({'action': 'scan'})
        self.item = next(c for c in scan['candidates'] if c.get('package') == self.package)
        server.imported_action(dict(action='import', scan_token=scan['scan_token'], ids=[self.item['id']]))
        self.request = dict(id=self.item['id'], headset_id=scan['target']['headset_id'])

    def patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def fetch(self, url, path, maximum, auth=None):
        self.assertEqual(url, 'https://f-droid.org/repo/211.apk')
        self.assertIsNone(auth)
        Path(path).write_bytes(self.new.read_bytes())

    def synthetic(self, script):
        script = script.replace('"/etc/machine-id"', repr(str(self.hs['etc'] / 'machine-id')))
        return script.replace('cef = _cef_probe()', 'cef = json.loads(os.environ["TEST_CEF"])')

    def transport(self, argv, **kwargs):
        self.assertEqual(argv[:-1], ['ssh', 'unit-a'])
        args = shlex.split(argv[-1])
        self.assertEqual(args[0], 'python3')
        if '-c' in args:
            script = args[args.index('-c') + 1]
            if kwargs.get('stdin') != subprocess.DEVNULL:
                self.before_publish(kwargs['stdin'])
        else:
            script = self.synthetic(kwargs.pop('input'))
        cef = dict(running=True, active_account=self.account, running_appids=[], shortcuts=self.live_shortcuts)
        env = dict(os.environ, HOME=str(self.home), TEST_CEF=json.dumps(cef),
                   PATH=str(self.hs['bin']) + os.pathsep + os.environ['PATH'])
        return subprocess.run([sys.executable, '-I', '-c', script], env=env, **kwargs)

    def check(self):
        return server.imported_action(dict(self.request, action='check-update'))

    def apply(self, plan):
        return server.imported_action(dict(self.request, action='apply-update', token=plan['token']))

    def test_explicit_update_keeps_original_reference_launcher_and_data(self):
        before = snapshot_tree(self.home)
        plan = self.check()
        self.assertEqual((plan['current'], plan['available']), (210, 211))
        self.download.assert_not_called()
        self.assertEqual(before, snapshot_tree(self.home))
        saved = frame_existing._store_path().read_bytes()
        self.apply(plan)
        self.download.assert_called_once()
        self.assertEqual(saved, frame_existing._store_path().read_bytes())
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())
        self.assertEqual(next(self.folder.glob('app.apk.*.bak')).read_bytes(), self.old)
        after = snapshot_tree(self.home)
        self.assertEqual([k for k in before if after.get(k) != before[k]], [str(self.apk.relative_to(self.home))])
        self.assertEqual(len(after), len(before) + 1)
        self.assertNotIn('token', self.check())
        with self.assertRaises(server.Failure):
            self.apply(plan)

    def test_unverified_ambiguous_or_disabled_source_never_downloads(self):
        before = snapshot_tree(self.home)
        latest, old = self.records
        for records in ([], [latest], [latest, old, latest], [latest, dict(old, sha256='b' * 64)],
                        [dict(latest, signer=None), old], [dict(latest, signer='b' * 64), old]):
            self.records[:] = records
            with self.subTest(records=records), self.assertRaises(server.Failure):
                self.check()
        self.index.reset_mock()
        with mock.patch('apk_sources.search.resolve', return_value=(fdroid, {'builtin': True, 'enabled': False})):
            with self.assertRaises(server.Failure):
                self.check()
        self.index.assert_not_called()
        self.download.assert_not_called()
        self.assertEqual(before, snapshot_tree(self.home))

    def test_account_device_and_headset_switch_block_download(self):
        plan = self.check()
        self.device = 'unit-b'
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.device = 'unit-a'
        plan = self.check()
        self.account = '222222'
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.account = '111111'
        plan = self.check()
        (self.hs['etc'] / 'machine-id').write_text('different-unit')
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.download.assert_not_called()
        self.assertEqual(self.apk.read_bytes(), self.old)

    def test_changed_offer_or_multiple_apks_block_download(self):
        plan = self.check()
        self.records[0]['sha256'] = 'b' * 64
        with self.assertRaises(server.Failure):
            self.apply(plan)
        (self.folder / 'second.apk').write_bytes(self.old)
        with self.assertRaises(server.Failure):
            self.check()
        self.download.assert_not_called()

    def test_other_account_link_and_symlink_block_check_before_network(self):
        other = self.hs['acct1_vdf'].parents[2] / '222222/config/shortcuts.vdf'
        other.parent.mkdir(parents=True)
        other.write_bytes(self.hs['acct1_vdf'].read_bytes())
        with self.assertRaisesRegex(server.Failure, 'another Steam account'):
            self.check()
        other.unlink()
        original = self.folder / 'outside'
        self.apk.rename(original)
        self.apk.symlink_to(original)
        with self.assertRaises(server.Failure):
            self.check()
        self.index.assert_not_called()
        self.assertEqual(original.read_bytes(), self.old)

    def import_unlinked(self):
        scan = server.imported_action({'action': 'scan'})
        item = next(c for c in scan['candidates'] if c.get('package') == self.package)
        self.assertEqual(item['kind'], 'android_unlinked')
        server.imported_action(dict(action='import', scan_token=scan['scan_token'], ids=[item['id']]))
        self.request['id'] = item['id']

    def test_unlinked_folder_stays_unlinked(self):
        self.hs['acct1_vdf'].unlink()
        self.import_unlinked()
        self.apply(self.check())
        self.assertFalse(self.hs['acct1_vdf'].exists())
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())

    def test_uninspectable_shortcuts_block_unlinked_update_and_late_publish(self):
        shared = self.home / 'shared-shortcuts.vdf'
        self.hs['acct1_vdf'].rename(shared)
        other = self.hs['acct1_vdf'].parents[2] / '222222/config/shortcuts.vdf'
        other.parent.mkdir(parents=True)
        other.symlink_to(shared)
        before = snapshot_tree(self.home)
        self.import_unlinked()
        with self.assertRaises(server.Failure):
            self.check()
        self.index.assert_not_called()
        self.assertEqual(snapshot_tree(self.home), before)
        other.unlink()
        plan = self.check()
        self.before_publish = lambda stream: other.symlink_to(shared)
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.assertEqual(snapshot_tree(self.home), before)

    def test_interpreter_shortcut_in_another_account_blocks_update(self):
        other = self.hs['acct1_vdf'].parents[2] / '222222/config/shortcuts.vdf'
        other.parent.mkdir(parents=True)
        for start, options in [(self.folder, f'"{self.folder}/launch.sh"'), (self.folder, './launch.sh'),
                               (self.home, f'-c "exec bash {self.folder}/launch.sh"'),
                               (self.home, f'"$HOME/Applications/Android/{self.package}/app.apk"')]:
            other.write_bytes(build_shortcuts_vdf([dict(appid=3200000119, name='Same Game', exe='"/bin/bash"',
                                                        start_dir=f'"{start}"', launch_options=options)]))
            with self.subTest(options=options), self.assertRaisesRegex(server.Failure, 'another Steam account'):
                self.check()
        self.index.assert_not_called()

    def inactive_launcher(self, alias, name, *, relative=False):
        other = self.hs['acct1_vdf'].parents[2] / '222222/config/shortcuts.vdf'
        other.parent.mkdir(parents=True, exist_ok=True)
        path = alias / self.package / name
        start = alias if relative else self.home
        arg = path.relative_to(start) if relative else path
        other.write_bytes(build_shortcuts_vdf([dict(appid=3200000119, name='Game', exe='"/bin/bash"',
                                                    start_dir=f'"{start}"', launch_options=f'"{arg}"')]))

    def test_inactive_account_alias_blocks_linked_and_unlinked_apks_before_lookup(self):
        alias = self.home / 'Games' / 'Android'
        alias.parent.mkdir()
        alias.symlink_to(self.folder.parent, target_is_directory=True)
        for linked in (True, False):
            if not linked:
                self.hs['acct1_vdf'].unlink()
                self.import_unlinked()
            for name in ('launch.sh', 'app.apk'):
                self.inactive_launcher(alias, name)
                self.assertTrue((alias / self.package / name).samefile(self.folder / name))
                before = snapshot_tree(self.home)
                with self.subTest(linked=linked, name=name), self.assertRaisesRegex(server.Failure, 'another Steam account'):
                    self.check()
                self.assertEqual(snapshot_tree(self.home), before)
        self.index.assert_not_called()
        self.download.assert_not_called()

    def test_alias_retargeted_at_publish_with_unchanged_shortcut(self):
        alias = self.home / 'Game Library'
        unrelated = self.home / 'Elsewhere' / self.package
        unrelated.mkdir(parents=True)

        def retarget(stream):
            alias.unlink()
            alias.symlink_to(self.folder.parent, target_is_directory=True)

        self.before_publish = retarget
        for name in ('launch.sh', 'app.apk'):
            (unrelated / name).write_bytes(b'unrelated')
            alias.symlink_to(unrelated.parent, target_is_directory=True)
            self.inactive_launcher(alias, name, relative=name == 'app.apk')
            plan = self.check()
            with self.subTest(name=name), self.assertRaisesRegex(server.Failure, 'another Steam account'):
                self.apply(plan)
            self.assertTrue((alias / self.package / name).samefile(self.folder / name))
            self.assertEqual(self.apk.read_bytes(), self.old)
            self.assertFalse(list(self.folder.glob('*.bak')))
            self.assertFalse(list(self.folder.glob('.update-*')))
            alias.unlink()

    def test_unresolved_alias_blocks_but_unrelated_literal_can_update(self):
        alias = self.home / 'Other Games'
        unrelated = self.home / 'Elsewhere' / self.package
        alias.symlink_to(unrelated.parent, target_is_directory=True)
        self.inactive_launcher(alias, 'launch.sh')
        with self.assertRaises(server.Failure):
            self.check()
        self.index.assert_not_called()
        unrelated.mkdir(parents=True)
        launcher = unrelated / 'launch.sh'
        launcher.write_text('touch "$HOME/should-not-run"')
        self.apply(self.check())
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())
        self.assertEqual(launcher.read_text(), 'touch "$HOME/should-not-run"')
        self.assertFalse((self.home / 'should-not-run').exists())

    def test_ambiguous_embedded_launcher_is_not_executed(self):
        alias = self.home / 'Games'
        alias.symlink_to(self.folder.parent, target_is_directory=True)
        other = self.hs['acct1_vdf'].parents[2] / '222222/config/shortcuts.vdf'
        other.parent.mkdir(parents=True)
        options = f"""-c 'touch "$HOME/should-not-run"; bash "{alias / self.package}/launch.sh" --option'"""
        other.write_bytes(build_shortcuts_vdf([dict(appid=3200000119, name='Game', exe='"/bin/bash"',
                                                    start_dir=f'"{self.home}"', launch_options=options)]))
        with self.assertRaisesRegex(server.Failure, "Can't verify"):
            self.check()
        self.index.assert_not_called()
        self.assertFalse((self.home / 'should-not-run').exists())

    def inactive_argument(self, name, target, options, *, lepton=False, games=None, start_dir=None):
        # Keep the executable independent of special characters in a custom StartDir.
        executable_dir = self.home if games is not None else self.home / 'Games'
        games = games or self.home / 'Games'
        games.mkdir(parents=True, exist_ok=True)
        link = games / name
        link.symlink_to(target)
        exe = '/bin/bash'
        if lepton:
            exe = executable_dir / 'lepton'
            exe.write_text('#!/bin/sh\ntouch "$HOME/should-not-run"')
            exe.chmod(0o755)
        other = self.hs['acct1_vdf'].parents[2] / '222222/config/shortcuts.vdf'
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_bytes(build_shortcuts_vdf([dict(appid=3200000119, name='Game', exe=f'"{exe}"',
                                                    start_dir=f'"{games}"' if start_dir is None else start_dir,
                                                    launch_options=options.format(link=link))]))
        return link

    def test_quoted_home_names_are_also_literal_shortcut_paths(self):
        decoy = self.home / 'Downloads/Reader.apk'
        decoy.parent.mkdir(exist_ok=True)
        decoy.write_bytes(self.old)
        for linked in (True, False):
            root = self.home / ('Linked' if linked else 'Unlinked')
            root.mkdir()
            (root / 'app.apk').symlink_to(self.apk)
            if not linked:
                self.hs['acct1_vdf'].unlink()
                self.import_unlinked()
            for name, options in (
                    ('~', '"~"'),
                    ('~', '"./~"'),
                    ('~/Downloads/Reader.apk', 'waitforexitandrun -- "~/Downloads/Reader.apk"'),
                    ('~/Downloads/Reader.apk', '--input="~/Downloads/Reader.apk"'),
                    ('$HOME/Downloads/Reader.apk', "waitforexitandrun -- '$HOME/Downloads/Reader.apk'"),
                    ('${HOME}/Downloads/Reader.apk', "waitforexitandrun -- '${{HOME}}/Downloads/Reader.apk'")):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                lepton = name != '~'
                target = self.apk if lepton else self.folder / 'launch.sh'
                link = self.inactive_argument(name, target, options, lepton=lepton, games=root)
                self.assertTrue(link.samefile(target))
                self.assertTrue((root / 'app.apk').samefile(self.apk))
                before = snapshot_tree(self.home)
                with self.subTest(linked=linked, options=options), self.assertRaises(server.Failure):
                    self.check()
                self.assertEqual(snapshot_tree(self.home), before)
                link.unlink()
        self.index.assert_not_called()
        self.download.assert_not_called()

    def test_quoted_home_path_rechecked_before_download_and_publication(self):
        root = self.home / "Reader Games'"
        (root / '~').mkdir(parents=True)
        decoy = self.home / 'Reader.apk'
        decoy.write_bytes(self.old)
        unrelated = self.home / 'unrelated'
        unrelated.write_bytes(b'other')
        link = self.inactive_argument('~/Reader.apk', unrelated, 'waitforexitandrun -- "~/Reader.apk"',
                                      lepton=True, games=root)
        self.assert_retarget_blocked(link, 'app.apk', unrelated)
        self.assertEqual(decoy.read_bytes(), self.old)

    def test_home_expansion_still_checks_the_expanded_target(self):
        root = self.home / 'Library'
        (root / '~').mkdir(parents=True)
        (self.home / 'Reader.apk').symlink_to(self.apk)
        unrelated = self.home / 'unrelated'
        unrelated.write_bytes(b'other')
        self.inactive_argument('~/Reader.apk', unrelated, 'waitforexitandrun -- ~/Reader.apk',
                               lepton=True, games=root)
        with self.assertRaises(server.Failure):
            self.check()
        self.index.assert_not_called()
        (self.home / 'Reader.apk').unlink()
        (self.home / 'Reader.apk').write_bytes(b'unrelated')
        (root / '~/Reader.apk').unlink()  # an ordinary home path has no literal counterpart
        self.apply(self.check())
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())
        self.assertEqual(unrelated.read_bytes(), b'other')
        self.assertFalse((self.home / 'should-not-run').exists())

    def test_literal_equals_paths_block_before_lookup(self):
        root = self.home / 'Library'
        (root / 'Books').mkdir(parents=True)
        (root / 'app.apk').symlink_to(self.apk)
        for linked in (True, False):
            if not linked:
                self.hs['acct1_vdf'].unlink()
                self.import_unlinked()
            for literal, options, target in (
                    ('type=Books/Reader.apk', 'waitforexitandrun -- "type=Books/Reader.apk"', 'app.apk'),
                    ('type=Books/Play.sh', '"type=Books/Play.sh"', 'launch.sh'),
                    ('type=Books/Play.sh', '-- "./type=Books/Play.sh"', 'launch.sh'),
                    ('--input=Books/Open', '-- "--input=Books/Open"', 'app.apk'),
                    ('--input=Books/Open', '--input="Books/Open"', 'app.apk'),
                    ('type=Books/ Read Me ', '-- "type=Books/ Read Me "', 'app.apk')):
                (root / literal).parent.mkdir(exist_ok=True)
                decoy = root / literal.split('=', 1)[1]
                decoy.write_bytes(b'unrelated')
                link = self.inactive_argument(literal, self.folder / target, options,
                                              lepton=target == 'app.apk', games=root)
                self.assertTrue(link.samefile(self.folder / target))
                before = snapshot_tree(self.home)
                with self.subTest(linked=linked, options=options), self.assertRaises(server.Failure):
                    self.check()
                self.assertEqual(snapshot_tree(self.home), before)
                link.unlink()
        self.index.assert_not_called()
        self.download.assert_not_called()

    def test_attached_option_still_checks_value_when_literal_also_exists(self):
        root = self.home / 'Library'
        (root / '--input=Books').mkdir(parents=True)
        (root / '--input=Books/Open').write_bytes(b'unrelated')
        (root / 'Books').mkdir()
        self.inactive_argument('Books/Open', self.apk, '--label=-- --input="Books/Open"', lepton=True, games=root)
        with self.assertRaisesRegex(server.Failure, 'another Steam account'):
            self.check()
        self.index.assert_not_called()

    def test_unresolved_positional_path_cannot_fall_back_to_option_value(self):
        root = self.home / "Reader Games'"
        (root / 'Books').mkdir(parents=True)
        (root / 'Books/Open').write_bytes(b'unrelated')
        (root / 'type=Books').mkdir()
        link = self.inactive_argument('type=Books/Open', self.home / 'missing', '-- "type=Books/Open"',
                                      lepton=True, games=root)
        with self.assertRaisesRegex(server.Failure, "Can't verify"):
            self.check()
        link.unlink()
        link.symlink_to(self.apk)
        with self.assertRaisesRegex(server.Failure, 'another Steam account'):
            self.check()
        self.index.assert_not_called()

    def test_after_double_dash_only_the_complete_positional_path_is_used(self):
        root = self.home / 'Library'
        (root / 'Books').mkdir(parents=True)
        (root / 'Books/Reader.apk ').symlink_to(self.apk)
        (root / 'type=Books').mkdir()
        (root / 'type=Books/Reader.apk').symlink_to(self.apk)
        unrelated = self.home / 'other file'
        unrelated.write_bytes(b'other')
        (root / 'Books/Open').symlink_to(self.apk)
        (root / '--input=Books').mkdir()
        (root / '--input=Books/Open').write_bytes(b'unrelated')
        options = ('--quiet --mode=flat --width 1280 --url=https://example.invalid/a '
                   '-- "type=Books/Reader.apk " "--input=Books/Open"')
        link = self.inactive_argument('type=Books/Reader.apk ', unrelated, options, lepton=True, games=root)
        self.apply(self.check())
        self.assertTrue(link.samefile(unrelated))
        self.assertEqual(unrelated.read_bytes(), b'other')
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())
        self.assertFalse((self.home / 'should-not-run').exists())

    def test_literal_equals_link_rechecked_before_download_and_publication(self):
        root = self.home / 'Library'
        (root / 'type=Books').mkdir(parents=True)
        (root / 'Books').mkdir()
        (root / 'app.apk').symlink_to(self.apk)
        unrelated = self.home / 'unrelated'
        unrelated.write_bytes(b'other')
        for name, target in (('Reader.apk', 'app.apk'), ('Play.sh', 'launch.sh')):
            (root / 'Books' / name).write_bytes(b'decoy')
            literal = f'type=Books/{name}'
            lepton = target == 'app.apk'
            options = f'waitforexitandrun -- "{literal}"' if lepton else f'"{literal}"'
            link = self.inactive_argument(literal, unrelated, options, lepton=lepton, games=root)
            self.assert_retarget_blocked(link, target, unrelated)

    def test_bare_alias_preserves_literal_quotes_in_start_dir(self):
        for linked in (True, False):
            if not linked:
                self.hs['acct1_vdf'].unlink()
                self.import_unlinked()
            for dirname, quote, name, target in (
                    ("'Reader'", '"', 'Reader.apk', 'app.apk'),
                    ("Players'", '"', 'Play.sh', 'launch.sh'),
                    ('Books"', "'", 'Open', 'app.apk'),
                    ("Readers'", '', 'Play', 'launch.sh')):
                games = self.home / 'Games' / dirname
                # A lossy parser can still find a valid but unrelated directory.
                decoy = games.with_name(dirname[:-1])
                decoy.mkdir(parents=True, exist_ok=True)
                (decoy / name).write_bytes(b'other')
                lepton = target == 'app.apk'
                options = f'waitforexitandrun -- "{name}"' if lepton else f'"{name}"'
                link = self.inactive_argument(name, self.folder / target, options, lepton=lepton,
                                              games=games, start_dir=f'{quote}{games}{quote}')
                if not lepton:
                    (games / 'app.apk').symlink_to(self.apk)
                self.assertTrue(link.samefile(self.folder / target))
                before = snapshot_tree(self.home)
                with self.subTest(linked=linked, dirname=dirname):
                    with self.assertRaisesRegex(server.Failure, 'another Steam account'):
                        self.check()
                self.assertEqual(snapshot_tree(self.home), before)
                link.unlink()
                if not lepton:
                    (games / 'app.apk').unlink()
        self.index.assert_not_called()
        self.download.assert_not_called()

    def test_bare_alias_requires_a_verifiable_start_dir(self):
        games = self.home / 'Games'
        games.mkdir()
        (games / 'broken').symlink_to(games / 'missing', target_is_directory=True)
        (games / 'file').write_bytes(b'not a directory')
        decoy = self.home / 'Other'
        decoy.mkdir()
        (decoy / 'Open').write_bytes(b'other')
        for start in ('', 'Other', f'"{decoy}', f'"{decoy}\'', f'"{games}/missing"',
                      f'"{games}/broken"', f'"{games}/file"'):
            link = self.inactive_argument('Open', self.apk, 'waitforexitandrun -- "Open"',
                                          lepton=True, start_dir=start)
            with self.subTest(start=start), self.assertRaises(server.Failure):
                self.check()
            link.unlink()
        self.index.assert_not_called()
        self.download.assert_not_called()

    def test_quoted_start_dir_rechecked_before_download_and_publication(self):
        unrelated = self.home / 'unrelated'
        unrelated.write_bytes(b'other')
        for name, target in (('Reader.apk', 'app.apk'), ('Play.sh', 'launch.sh')):
            games = self.home / 'Games' / "Players'"
            lepton = target == 'app.apk'
            options = f'waitforexitandrun -- "{name}"' if lepton else f'"{name}"'
            link = self.inactive_argument(name, unrelated, options, lepton=lepton, games=games)
            if not lepton:
                (games / 'app.apk').symlink_to(self.apk)

            self.assert_retarget_blocked(link, target, unrelated)

    def assert_retarget_blocked(self, link, target, unrelated):
        def retarget(stream):
            link.unlink()
            link.symlink_to(self.folder / target)

        plan = self.check()
        retarget(None)
        self.index.reset_mock()
        self.download.reset_mock()
        self.before_publish = mock.Mock()
        with self.assertRaisesRegex(server.Failure, 'another Steam account'):
            self.apply(plan)
        self.index.assert_not_called()
        self.download.assert_not_called()
        self.before_publish.assert_not_called()
        link.unlink()
        link.symlink_to(unrelated)
        self.before_publish = mock.Mock(side_effect=retarget)
        with self.assertRaisesRegex(server.Failure, 'another Steam account'):
            self.apply(self.check())
        self.before_publish.assert_called_once()
        self.assertTrue(link.samefile(self.folder / target))
        self.assertEqual(self.apk.read_bytes(), self.old)
        self.assertFalse(list(self.folder.glob('*.bak')))
        self.assertFalse(list(self.folder.glob('.update-*')))

    def test_quoted_start_dir_ignores_shared_file_in_different_directory(self):
        games = self.home / 'Games' / "Players'"
        decoy = games.with_name('Players')
        decoy.mkdir(parents=True)
        (decoy / 'Reader.apk').symlink_to(self.apk)
        unrelated = self.home / 'other file'
        unrelated.write_bytes(b'other')
        link = self.inactive_argument('Reader.apk', unrelated, '--quiet waitforexitandrun -- "Reader.apk"',
                                      lepton=True, games=games)
        self.apply(self.check())
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())
        self.assertTrue(link.samefile(unrelated))
        self.assertEqual(unrelated.read_bytes(), b'other')
        self.assertFalse((self.home / 'should-not-run').exists())

    def test_absolute_argument_and_flags_need_no_start_dir(self):
        unrelated = self.home / 'other file'
        unrelated.write_bytes(b'other')
        self.inactive_argument('Other', unrelated, '--quiet -v --url=https://example.invalid/ -- "{link}"',
                               lepton=True, start_dir='')
        self.apply(self.check())
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())
        self.assertEqual(unrelated.read_bytes(), b'other')

    def test_start_dir_disappearing_at_publication_blocks_replacement(self):
        games = self.home / "Players'"
        unrelated = self.home / 'other file'
        unrelated.write_bytes(b'other')
        self.inactive_argument('Open', unrelated, '"Open"', games=games)
        plan = self.check()
        self.before_publish = lambda stream: games.rename(self.home / 'moved')
        with self.assertRaisesRegex(server.Failure, "Can't verify"):
            self.apply(plan)
        self.assertTrue((self.home / 'moved' / 'Open').samefile(unrelated))
        self.assertEqual(self.apk.read_bytes(), self.old)
        self.assertFalse(list(self.folder.glob('*.bak')))
        self.assertFalse(list(self.folder.glob('.update-*')))

    def test_renamed_file_links_block_linked_and_unlinked_before_lookup(self):
        for linked in (True, False):
            if not linked:
                self.hs['acct1_vdf'].unlink()
                self.import_unlinked()
            for name, target, options in (
                    ('Play.sh', 'launch.sh', '"{link}"'),
                    ('Reader.apk', 'app.apk', 'waitforexitandrun -- "{link}"'),
                    ('Open Me', 'launch.sh', '"Open Me"'),
                    ('game.payload', 'app.apk', '--input="./game.payload"'),
                    ('reader', 'app.apk', 'waitforexitandrun -- reader')):
                link = self.inactive_argument(name, self.folder / target, options, lepton=target == 'app.apk')
                self.assertTrue(link.samefile(self.folder / target))
                before = snapshot_tree(self.home)
                with self.subTest(linked=linked, name=name), self.assertRaisesRegex(server.Failure, 'another Steam account'):
                    self.check()
                self.assertEqual(snapshot_tree(self.home), before)
                link.unlink()
        self.index.assert_not_called()
        self.download.assert_not_called()

    def test_renamed_link_retargeted_at_publish(self):
        unrelated = self.home / 'unrelated'
        unrelated.write_bytes(b'other')
        for name, target, options in (('Play.sh', 'launch.sh', '"{link}"'),
                                      ('Reader.apk', 'app.apk', 'waitforexitandrun -- "{link}"'),
                                      ('Open', 'launch.sh', 'Open')):
            link = self.inactive_argument(name, unrelated, options, lepton=target == 'app.apk')
            plan = self.check()

            def retarget(stream):
                link.unlink()
                link.symlink_to(self.folder / target)

            self.before_publish = retarget
            with self.subTest(name=name), self.assertRaisesRegex(server.Failure, 'another Steam account'):
                self.apply(plan)
            self.assertTrue(link.samefile(self.folder / target))
            self.assertEqual(self.apk.read_bytes(), self.old)
            self.assertFalse(list(self.folder.glob('*.bak')))
            self.assertFalse(list(self.folder.glob('.update-*')))

    def test_dangling_bare_link_is_uncertain_but_unrelated_options_are_allowed(self):
        unrelated = self.home / 'other file'
        link = self.inactive_argument('Other', unrelated,
                                      '--quiet --mode=flat --width 1280 --url=https://example.invalid/a '
                                      '--directory="$HOME/Games" waitforexitandrun -- Other', lepton=True)
        with self.assertRaisesRegex(server.Failure, "Can't verify"):
            self.check()
        self.index.assert_not_called()
        unrelated.write_bytes(b'other')
        self.apply(self.check())
        self.assertTrue(link.samefile(unrelated))
        self.assertEqual(unrelated.read_bytes(), b'other')
        self.assertEqual(self.apk.read_bytes(), self.new.read_bytes())
        self.assertFalse((self.home / 'should-not-run').exists())

    def test_disable_while_hashing_blocks_index(self):
        remote = frame_import_update._remote

        def disable(*args):
            result = remote(*args)
            server.source_manage(dict(action='enable', source='fdroid', enabled=False))
            return result

        with mock.patch.object(frame_import_update, '_remote', side_effect=disable), self.assertRaises(server.Failure):
            self.check()
        self.index.assert_not_called()

    def test_disable_while_loading_index_blocks_download(self):
        plan = self.check()

        def disable(source, **kwargs):
            if kwargs.get('allow_stale') is False:
                server.source_manage(dict(action='enable', source='fdroid', enabled=False))
            return self.index.return_value

        self.index.side_effect = disable
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.download.assert_not_called()
        self.assertEqual(self.apk.read_bytes(), self.old)

    def test_disable_during_cache_check_blocks_apk_request(self):
        plan = self.check()

        def disable(path):
            server.source_manage(dict(action='enable', source='fdroid', enabled=False))
            return False

        with mock.patch.object(fdroid._web, 'touch', side_effect=disable), self.assertRaises(server.Failure):
            self.apply(plan)
        self.download.assert_not_called()
        self.assertEqual(self.apk.read_bytes(), self.old)

    def test_truncated_transfer_and_late_account_switch_leave_no_partial_files(self):
        before = snapshot_tree(self.home)
        for change in (lambda stream: stream.seek(10), lambda stream: setattr(self, 'account', '222222')):
            self.before_publish = change
            plan = self.check()
            with self.assertRaises(server.Failure):
                self.apply(plan)
            self.assertEqual(before, snapshot_tree(self.home))

    def test_last_moment_target_swap_preserves_user_file(self):
        self.before_publish = lambda stream: self.apk.write_bytes(b'replaced outside the app')
        with self.assertRaises(server.Failure):
            self.apply(self.check())
        self.assertEqual(self.apk.read_bytes(), b'replaced outside the app')
        self.assertFalse(list(self.folder.glob('*.bak')))

    def active_alias(self, *, live=False, fixed_exe=False):
        alias = self.home / 'Current'
        alias.symlink_to(self.folder, target_is_directory=True)
        copy = self.home / 'Playback'
        copy.mkdir()
        for name in ('app.apk', 'launch.sh'):
            self.assertTrue((alias / name).samefile(self.folder / name))
            (copy / name).write_bytes((self.folder / name).read_bytes())
        row = dict(appid=3200000102, name='External VR Game', vr=True,
                   exe=f'"{self.folder if fixed_exe else alias}/launch.sh"',
                   start_dir=f'"{self.folder if live else alias}"')
        if live:
            self.live_shortcuts = [row]
        else:
            self.hs['acct1_vdf'].write_bytes(build_shortcuts_vdf([row]))

        def retarget(stream):
            alias.unlink()
            alias.symlink_to(copy, target_is_directory=True)

        return retarget

    def test_active_alias_must_still_resolve_to_launcher_at_publication(self):
        self.before_publish = self.active_alias()
        vdf = self.hs['acct1_vdf'].read_bytes()
        before = snapshot_tree(self.folder)
        plan = self.check()
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.assertTrue((self.home / 'Current').samefile(self.home / 'Playback'))
        self.assertEqual(self.hs['acct1_vdf'].read_bytes(), vdf)
        self.assertEqual(snapshot_tree(self.folder), before)
        self.assertEqual((self.home / 'Playback/app.apk').read_bytes(), self.old)

    def test_changed_active_alias_blocks_before_download(self):
        retarget = self.active_alias()
        plan = self.check()
        retarget(None)
        with self.assertRaises(server.Failure):
            self.apply(plan)
        self.download.assert_not_called()

    def test_live_shortcut_retarget_blocks_even_if_saved_launcher_still_matches(self):
        self.before_publish = self.active_alias(live=True)
        before = snapshot_tree(self.folder)
        with self.assertRaises(server.Failure):
            self.apply(self.check())
        self.assertTrue((self.home / 'Current').samefile(self.home / 'Playback'))
        self.assertEqual(snapshot_tree(self.folder), before)

    def test_active_working_directory_alone_cannot_change_during_transfer(self):
        self.before_publish = self.active_alias(fixed_exe=True)
        before = snapshot_tree(self.folder)
        with self.assertRaises(server.Failure):
            self.apply(self.check())
        self.assertTrue((self.home / 'Current').samefile(self.home / 'Playback'))
        self.assertEqual(snapshot_tree(self.folder), before)

    def test_stable_active_alias_keeps_shortcut_and_refreshes_version(self):
        self.active_alias()
        vdf = self.hs['acct1_vdf'].read_bytes()
        self.apply(self.check())
        item, = server.imported_action({'action': 'refresh'})['items']
        self.assertEqual((item['status'], item['version_code']), ('ready', 211))
        self.assertEqual(self.hs['acct1_vdf'].read_bytes(), vdf)
        self.assertEqual((self.home / 'Current/app.apk').read_bytes(), self.new.read_bytes())

    def test_wrong_manifest_or_download_hash_leaves_original(self):
        self.new.write_bytes(self.old)
        with self.assertRaisesRegex(server.Failure, 'SHA-256'):
            self.apply(self.check())
        self.records[0]['sha256'] = hashlib.sha256(self.old).hexdigest()
        with self.assertRaisesRegex(server.Failure, "Can't verify"):
            self.apply(self.check())
        self.assertEqual(self.apk.read_bytes(), self.old)
