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
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'ui'))
import frame_android as android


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

        def ssh(cmd, input=None):
            if cmd.startswith('podman ps'):
                return ''
            return subprocess.run(['/bin/sh', '-c', cmd], cwd=self.home, input=input, check=True,
                                  env=dict(os.environ, HOME=tmp.name), text=True,
                                  capture_output=True, timeout=10).stdout
        remote = patch.object(android, 'ssh', side_effect=ssh)
        remote.start()
        self.addCleanup(remote.stop)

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
            android.list_apps(issues=[])  # backup discovery stays read-only
            self.assertEqual(script.read_bytes(), self.legacy)
            self.assertEqual(len(android.list_apps()), 1)
            self.assertEqual(script.read_bytes(), Path(android.LAUNCHER).read_bytes())
            self.assertEqual(script.stat().st_mode & 0o777, 0o700)
            updated = script.stat()
            android.list_apps()
            self.assertTrue(os.path.samestat(updated, script.stat()))
            self.assertEqual(before, siblings())
            steam.assert_not_called()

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
        self.assertEqual(len(android.list_apps()), len(scripts))
        self.assertEqual([s.read_bytes() for s in scripts], before)
        self.assertTrue(linked.is_symlink())

    def test_busy_directory_retries_on_next_listing(self):
        import fcntl
        script = self.install('busy')
        fd = os.open(script.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertEqual(len(android.list_apps()), 1)
            self.assertEqual(script.read_bytes(), self.legacy)
        finally:
            os.close(fd)
        android.list_apps()
        self.assertEqual(script.read_bytes(), Path(android.LAUNCHER).read_bytes())
