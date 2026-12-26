"""Upgrade only the stock per-app launcher when Installed apps loads."""
import sandbox  # noqa: F401
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_android as android


class LauncherBundle(unittest.TestCase):
    def test_shipped_launcher_is_recognized(self):
        digest = hashlib.sha256(Path(android.LAUNCHER).read_bytes()).hexdigest()
        self.assertIn(digest, android.LAUNCHER_UPGRADES | {android.LEGACY_LAUNCHER[1]})


@unittest.skipUnless(sys.platform.startswith('linux'), 'Frame filesystem and shell')
class LauncherRefresh(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.legacy = b'#!/bin/bash\necho old\n'
        identity = len(self.legacy), hashlib.sha256(self.legacy).hexdigest()
        old = patch.object(android, 'LEGACY_LAUNCHER', identity)
        old.start()
        self.addCleanup(old.stop)

        bundled = hashlib.sha256(Path(android.LAUNCHER).read_bytes()).hexdigest()
        allowed = patch.object(android, 'LAUNCHER_UPGRADES', {bundled})
        allowed.start()
        self.addCleanup(allowed.stop)
        self.before = ''

        def ssh(cmd, input=None, **kwargs):
            if cmd.startswith('podman ps'):
                return ''
            return subprocess.run(['/bin/sh', '-c', cmd], cwd=self.home, input=self.before + input, check=True,
                                  env=dict(os.environ, HOME=tmp.name), text=True,
                                  capture_output=True, timeout=10).stdout
        remote = patch.object(android, 'ssh', side_effect=ssh)
        remote.start()
        self.addCleanup(remote.stop)

    def refresh(self):
        apps = android.list_apps()
        android.refresh_launchers(apps)
        return apps

    def install(self, name):
        pkg = 'org.example.' + name
        folder = self.home / android.APPS_DIR / pkg
        folder.mkdir(parents=True)
        meta = dict(package=pkg, instance=android.instance_id(pkg), shortcut=3312345678)
        (folder / 'meta.json').write_text(json.dumps(meta))
        (folder / 'instance.id').write_text(str(meta['instance']) + '\n')
        (folder / 'shortcut.id').write_text(str(meta['shortcut']))
        (folder / 'app.apk').write_bytes(b'private')
        (folder / 'app.apk').chmod(0o600)
        script = folder / 'launch.sh'
        script.write_bytes(self.legacy)
        script.chmod(0o700)
        return script

    def test_library_refreshes_once_without_reinstall_or_steam_edits(self):
        script = self.install('stock')

        def siblings():
            return {p.name: (p.read_bytes(), p.stat().st_mode) for p in script.parent.iterdir() if p != script}

        before = siblings()
        with patch.object(android, 'shortcut_tool') as steam:
            android.list_apps()
            android.list_apps(issues=[])  # backup discovery stays read-only
            self.assertEqual(script.read_bytes(), self.legacy)
            self.assertEqual(len(self.refresh()), 1)
            self.assertEqual(script.read_bytes(), Path(android.LAUNCHER).read_bytes())
            self.assertEqual(script.stat().st_mode & 0o777, 0o700)
            updated = script.stat()
            self.refresh()
            self.assertTrue(os.path.samestat(updated, script.stat()))
            after = siblings()
            backup, = after.keys() - before.keys()
            self.assertTrue(backup.startswith('launch.sh.before-refresh-'))
            self.assertEqual(after.pop(backup)[0], self.legacy)
            self.assertEqual(before, after)
            steam.assert_not_called()

    def test_open_writer_can_save_after_refresh(self):
        script = self.install('openwriter')
        prior = script.with_name('launch.sh.before-refresh-prior')
        prior.write_bytes(b'earlier edit')
        with script.open('ab') as editor:
            original = os.fstat(editor.fileno())
            self.refresh()
            self.assertEqual(script.read_bytes(), Path(android.LAUNCHER).read_bytes())
            editor.write(b'echo personal-edit\n')
        self.refresh()
        saved = [p for p in script.parent.iterdir() if os.path.samestat(original, p.stat())]
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0].read_bytes(), self.legacy + b'echo personal-edit\n')
        self.assertEqual(prior.read_bytes(), b'earlier edit')

    def test_custom_linked_inconsistent_and_recovering_apps_are_untouched(self):
        custom = self.install('custom')
        custom.write_bytes(self.legacy.replace(b'old', b'mod'))
        linked = self.install('linked')
        target = self.home / 'personal'
        linked.rename(target)
        linked.symlink_to(target)
        recovery = self.install('recovery')
        (recovery.parent / '.frame-update-backup').mkdir()
        mismatch = self.install('mismatch')
        (mismatch.parent / 'shortcut.id').write_text('42')
        moved = self.install('moved')
        moved.parent.rename(self.home / 'other')
        moved.parent.symlink_to(self.home / 'other')
        scripts = [custom, linked, recovery, mismatch, moved]
        before = [s.read_bytes() for s in scripts]
        self.assertEqual(len(self.refresh()), len(scripts))
        self.assertEqual([s.read_bytes() for s in scripts], before)
        self.assertTrue(linked.is_symlink())

    def test_busy_directory_retries_on_next_listing(self):
        import fcntl
        script = self.install('busy')
        fd = os.open(script.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(len(self.refresh()), 1)
            self.assertEqual(script.read_bytes(), self.legacy)
        finally:
            os.close(fd)
        self.refresh()
        self.assertEqual(script.read_bytes(), Path(android.LAUNCHER).read_bytes())

    def test_editor_save_at_publication_survives(self):
        script = self.install('race')
        self.before = f'''
import sys
from pathlib import Path
def save(event, args):
    if event == 'ctypes.dlsym' and args[1] == 'renameat2':
        edit = Path('editor-save')
        if edit.exists():
            edit.replace(Path({str(script)!r}))
sys.addaudithook(save)
'''
        edit = self.home / 'editor-save'
        edit.write_bytes(b'personal edit')
        self.refresh()
        self.assertFalse(edit.exists())
        self.assertEqual(script.read_bytes(), b'personal edit')

    def test_incomplete_bundle_leaves_app_eligible_for_retry(self):
        script = self.install('truncated')
        partial = self.home / 'partial'
        partial.write_bytes(Path(android.LAUNCHER).read_bytes()[:128])
        with patch.object(android, 'LAUNCHER', str(partial)):
            self.assertEqual(len(self.refresh()), 1)
        self.assertEqual(script.read_bytes(), self.legacy)
        self.refresh()
        self.assertEqual(script.read_bytes(), Path(android.LAUNCHER).read_bytes())

    def test_only_the_addressed_headset_can_refresh(self):
        import server
        script = self.install('second')
        handler = server.Handler.__new__(server.Handler)
        handler.path = '/api/android'
        handler.local_request = lambda: True
        handler.send_json, handler.send_error_json = Mock(), Mock()
        link = Mock()
        link.active_device.return_value = {'id': 'b'}
        with patch.object(server, 'LOCAL', False), patch.object(server, 'LINK', link), \
                patch.object(server, 'ensure_master'), patch.object(server, 'backfill_art'), \
                patch.object(android, 'runtimes', return_value=[], create=True), \
                patch.object(server.frame_existing, 'list_imported', side_effect=android.FrameError('offline')), \
                patch.object(server.apk_search, 'artwork_for', return_value={}):
            handler.headers = {'X-Frame-UI': '1'}
            handler.do_GET()
            self.assertEqual(len(handler.send_json.call_args.args[0]['apps']), 1)
            self.assertEqual(script.read_bytes(), self.legacy)
            handler.headers['X-Frame-Device'] = 'a'
            handler.do_GET()
            self.assertEqual(handler.send_error_json.call_args.args[1], 409)
            self.assertEqual(script.read_bytes(), self.legacy)
            handler.headers['X-Frame-Device'] = 'b'
            handler.do_GET()
            self.assertEqual(script.read_bytes(), Path(android.LAUNCHER).read_bytes())
